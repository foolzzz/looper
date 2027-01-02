"""Tests for live worker budget admission, Codex billing, unknown usage, recovery settlement, and circuit fallback."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    agent_settings,
    cost_guard,
    cost_guard_settings,
    fallback_policy,
    live_workers as lw_mod,
    smart_routing,
    smart_routing_circuit,
    smart_routing_engine,
)
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec, _LiveHandle
from looper.agents.llmrec import LlmrecRoute, control as llmrec_control
from looper.agents.run_usage import CostStatus, Usage
from looper.agents.runtimes import CostSource
from looper.agents.runtimes.codex import CodexStream, codex_total_usage
from looper.agents.runtimes.codex_steer import exec_events
from looper.agents.runtimes.live_session import CodexLiveSession, LiveTurnResult
from looper.agents.runtimes.pricing import ModelPrice
from looper.db import (
    agent_setting_layers,
    cost_guard as db_cost_guard,
    live_workers as db_live_workers,
    llm_records as db_llm_records,
    profile_registry as db_profiles,
    session_journal as db_session_journal,
    smart_routing_circuit as db_circuit,
    system_settings,
)


def _make_launch(
    *,
    model: str = "gpt-6.1-sol",
    max_budget_usd: float | None = 1.0,
    auth: str = "api_key",
    cost_source: CostSource = CostSource.PROVIDER_PRICE,
    price_fn: Any = None,
    llmrec: Any = None,
    runtime_type: str = "codex",
) -> Any:
    provider = SimpleNamespace(id="prov-test", name="prov-test", auth=auth)
    runtime = SimpleNamespace(type=runtime_type, name=runtime_type)
    profile = SimpleNamespace(id="prof-test", name="prof-test", provider=provider, runtime=runtime)
    return SimpleNamespace(
        model=model,
        max_budget_usd=max_budget_usd,
        profile=profile,
        runtime=runtime,
        cost_source=cost_source,
        price=price_fn,
        llmrec=llmrec,
        record=lambda: {"llm_model": model},
    )


class _CompletePricer:
    def __init__(self, mp: ModelPrice) -> None:
        self._mp = mp

    def model_price(self, _model: str) -> ModelPrice:
        return self._mp

    def __call__(self, _model: str, usage: Usage) -> float | None:
        return self._mp.cost(usage)


def _make_handle(
    *,
    dispatch_id: str,
    seat_key: str,
    role_kind: str,
    session: Any,
    launch: Any,
    tmp_path: Path,
    task_id: str = "task-budget-1",
    resume_session_id: str | None = None,
) -> _LiveHandle:
    prompt_file = tmp_path / f"{seat_key}.md"
    prompt_file.write_text("# Worker Prompt\nDo the work.\n", encoding="utf-8")
    spec = WorkerSessionSpec(
        dispatch_id=dispatch_id,
        task_id=task_id,
        seat_key=seat_key,
        role_kind=role_kind,
        role_key=seat_key,
        work_dir=str(tmp_path),
        prompt_file=prompt_file,
        prompt_signature="sig-1",
        profile_id=None,
        project_id="proj-1",
        resume_session_id=resume_session_id,
    )
    return _LiveHandle(
        dispatch_id=dispatch_id,
        task_id=task_id,
        manager_id="mgr-1",
        seat_key=seat_key,
        role_kind=role_kind,
        role_key=seat_key,
        work_dir=str(tmp_path),
        prompt_signature="sig-1",
        run_id=f"live-{dispatch_id}",
        session=session,
        session_spec=spec,
        launch=launch,
    )


def _stub_live_worker_db(monkeypatch: pytest.MonkeyPatch, records: dict[int, dict[str, Any]]) -> dict[str, Any]:
    next_id = {"v": 100}
    dispatches: dict[str, dict[str, Any]] = {}

    async def fake_start_record(**kwargs: Any) -> int:
        next_id["v"] += 1
        rid = next_id["v"]
        records[rid] = {"id": rid, "status": "running", **kwargs}
        return rid

    async def fake_finish_record(record_id: int, **kwargs: Any) -> bool:
        rec = records[record_id]
        rec.update(kwargs)
        return True

    async def fake_get_dispatch(dispatch_id: str) -> dict[str, Any]:
        return dispatches.setdefault(dispatch_id, {"id": dispatch_id, "turn_count": 0})

    async def fake_update_dispatch(dispatch_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        row = dispatches.setdefault(dispatch_id, {"id": dispatch_id, "turn_count": 0})
        row.update(updates)
        return dict(row)

    monkeypatch.setattr(db_llm_records, "start_record", fake_start_record)
    monkeypatch.setattr(db_llm_records, "finish_record", fake_finish_record)
    monkeypatch.setattr(db_llm_records, "append_events", AsyncMock(return_value=None))
    monkeypatch.setattr(db_live_workers, "get_dispatch", fake_get_dispatch)
    monkeypatch.setattr(db_live_workers, "update_dispatch", fake_update_dispatch)
    monkeypatch.setattr(db_live_workers, "append_provider_handle_link", AsyncMock(return_value=None))
    monkeypatch.setattr(db_session_journal, "record_turn_to_journal", AsyncMock(return_value=None))
    monkeypatch.setattr(lw_mod, "default_idle_ttl_seconds", AsyncMock(return_value=60))
    return dispatches


# ---------------------------------------------------------------------------
# 1. Budget admission & reservation for Live Worker and Reviewer turns
# ---------------------------------------------------------------------------


def test_live_worker_budget_admission_blocks_second_concurrent_seat_with_zero_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records: dict[int, dict[str, Any]] = {}
    dispatches = _stub_live_worker_db(monkeypatch, records)

    # Configure cost_guard in ENFORCE mode with daily_usd=1.0; each seat estimates 0.8 USD.
    guard = cost_guard.Guard(
        cost_guard_settings.Config(mode=cost_guard_settings.Mode.ENFORCE, daily_usd=1.0)
    )
    now_utc = datetime.now(timezone.utc)

    async def fake_history(_now: Any, *, pool: Any = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for rec in records.values():
            rows.append({
                "id": rec["id"],
                "status": rec["status"],
                "run_kind": rec.get("run_kind", "worker"),
                "currency": cost_guard.Currency.PROVIDER.value,
                "task_id": rec.get("task_id"),
                "schedule_id": None,
                "cost_usd": rec.get("cost_usd"),
                "created_at": now_utc,
                "metadata": rec.get("metadata") or {},
            })
        return rows

    from looper.agents import usage_windows

    monkeypatch.setattr(cost_guard, "_guard", guard)
    monkeypatch.setattr(db_cost_guard, "history", fake_history)
    monkeypatch.setattr(db_cost_guard, "limits", AsyncMock(return_value={"tasks": {}, "schedules": {}}))
    monkeypatch.setattr(db_cost_guard, "context", AsyncMock(return_value={"tasks": {}, "schedules": {}}))
    monkeypatch.setattr(cost_guard, "_flush_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(usage_windows, "hold_for", AsyncMock(return_value=None))

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls = {"worker": 0, "reviewer": 0}

    class _SeatSession:
        runtime_type = "codex"
        can_steer = True
        session_id = "sid-seat"

        def __init__(self, key: str, *, wait_gate: bool) -> None:
            self._key = key
            self._wait_gate = wait_gate

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            calls[self._key] += 1
            if self._wait_gate:
                first_started.set()
                await release_first.wait()
            return LiveTurnResult(
                outcome="succeeded",
                summary=f"{self._key} done",
                input_tokens=1000,
                output_tokens=500,
                cost_usd=0.25,
            )

        async def stop(self) -> None:
            return None

    async def scenario() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path / "rt")
        h1 = _make_handle(
            dispatch_id="lw-1",
            seat_key="backend",
            role_kind="work",
            session=_SeatSession("worker", wait_gate=True),
            launch=_make_launch(max_budget_usd=0.8),
            tmp_path=tmp_path,
        )
        h2 = _make_handle(
            dispatch_id="lw-2",
            seat_key="reviewer",
            role_kind="review",
            session=_SeatSession("reviewer", wait_gate=False),
            launch=_make_launch(max_budget_usd=0.8),
            tmp_path=tmp_path,
        )
        pool._handles["lw-1"] = h1
        pool._handles["lw-2"] = h2

        t1 = asyncio.create_task(pool._run_turn_loop(h1, "implement feature", 1))
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # Seat 1 holds a 0.8 USD reservation; Seat 2 needs 0.8 USD > remaining 0.2 USD -> denied!
        await pool._run_turn_loop(h2, "review feature", 1)
        assert calls["reviewer"] == 0
        assert h2.state in ("failed", "released")
        assert dispatches["lw-2"]["last_outcome"] == "failed"

        # Finish Seat 1 and verify reservation is released and settled.
        release_first.set()
        await t1
        assert calls["worker"] == 1
        assert h1.state == "idle"
        assert len(guard._pending) == 0
        assert len(guard._records) == 0
        assert len(records) == 1
        rec = next(iter(records.values()))
        assert rec["status"] == "completed"
        assert "reservation" in rec["metadata"]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Codex Live cached input non-double-counting & cumulative thread delta
# ---------------------------------------------------------------------------


def test_codex_live_session_subtracts_cached_tokens_and_diffs_cumulative_turns() -> None:
    class _FakeCodexApp:
        def __init__(self) -> None:
            self.session_id = "thr-1"
            self.turn_no = 0
            self.stream = CodexStream(model="gpt-6.1-sol")

        async def start(self) -> str:
            return self.session_id

        async def run_turn(self, prompt: str):
            self.turn_no += 1
            if self.turn_no == 1:
                total = {
                    "inputTokens": 100,
                    "cachedInputTokens": 30,
                    "cacheWriteInputTokens": 10,
                    "outputTokens": 20,
                }
            else:
                total = {
                    "inputTokens": 200,
                    "cachedInputTokens": 60,
                    "cacheWriteInputTokens": 20,
                    "outputTokens": 40,
                }
            # Simulate raw cumulative system/codex_usage followed by CodexStream turn.completed events.
            yield {"type": "system", "subtype": "codex_usage", "usage": dict(total)}
            for raw in exec_events("turn/completed", {"turn": {"status": "completed"}}, total):
                for ev in self.stream.translate(raw):
                    yield ev

        async def stop(self) -> None:
            return None

    async def scenario() -> None:
        session = CodexLiveSession(_FakeCodexApp())  # type: ignore[arg-type]
        events: list[dict[str, Any]] = []

        async def on_event(ev: dict[str, Any]) -> None:
            events.append(ev)

        r1 = await session.run_turn("turn 1", on_event)
        assert r1.usage_reported is True
        assert r1.input_tokens == 60
        assert r1.cached_input_tokens == 30
        assert r1.cache_creation_tokens == 10
        assert r1.total_input_tokens == 100
        assert r1.output_tokens == 20

        r2 = await session.run_turn("turn 2", on_event)
        assert r2.usage_reported is True
        assert r2.input_tokens == 60
        assert r2.cached_input_tokens == 30
        assert r2.cache_creation_tokens == 10
        assert r2.total_input_tokens == 100
        assert r2.output_tokens == 20

    asyncio.run(scenario())


def test_codex_live_session_raw_cumulative_only_and_empty_usage_preserved() -> None:
    # Raw cumulative codex_usage without turn.completed usage event still diffs cleanly across turns.
    class _RawOnlyApp:
        def __init__(self) -> None:
            self.session_id = "thr-raw"
            self.turn_no = 0

        async def start(self) -> str:
            return self.session_id

        async def run_turn(self, prompt: str):
            self.turn_no += 1
            if self.turn_no == 1:
                yield {
                    "type": "system",
                    "subtype": "codex_usage",
                    "usage": {"inputTokens": 100, "cachedInputTokens": 30, "cacheWriteInputTokens": 10, "outputTokens": 20},
                }
            elif self.turn_no == 2:
                yield {
                    "type": "system",
                    "subtype": "codex_usage",
                    "usage": {"inputTokens": 200, "cachedInputTokens": 60, "cacheWriteInputTokens": 20, "outputTokens": 40},
                }
            yield {"type": "result", "subtype": "success", "is_error": False, "result": f"ok-{self.turn_no}"}

    async def scenario() -> None:
        session = CodexLiveSession(_RawOnlyApp())  # type: ignore[arg-type]
        r1 = await session.run_turn("t1", AsyncMock())
        r2 = await session.run_turn("t2", AsyncMock())
        r3 = await session.run_turn("t3", AsyncMock())

        assert (r1.input_tokens, r1.cached_input_tokens, r1.cache_creation_tokens, r1.total_input_tokens, r1.output_tokens) == (60, 30, 10, 100, 20)
        assert (r2.input_tokens, r2.cached_input_tokens, r2.cache_creation_tokens, r2.total_input_tokens, r2.output_tokens) == (60, 30, 10, 100, 20)
        assert r3.usage_reported is False

    asyncio.run(scenario())

    # Empty usage on turn/completed does not fabricate zero tokens or reset CodexStream baseline.
    stream = CodexStream(model="gpt-6.1-sol")
    stream.before = codex_total_usage({"inputTokens": 100, "cachedInputTokens": 30, "outputTokens": 20})
    empty_exec = exec_events("turn/completed", {"turn": {"status": "completed"}}, {})
    assert "usage" not in empty_exec[0]
    translated = stream.translate(empty_exec[0])
    assert len(translated) == 1
    assert translated[0]["type"] == "result"
    assert "modelUsage" not in translated[0]
    assert stream.before.input_tokens == 70


# ---------------------------------------------------------------------------
# 3. Unknown usage vs explicit zero & preserving runtime-reported bill
# ---------------------------------------------------------------------------


def test_live_worker_preserves_runtime_bill_and_unknown_usage_semantics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records: dict[int, dict[str, Any]] = {}
    _stub_live_worker_db(monkeypatch, records)
    pricer = _CompletePricer(ModelPrice(2.0, 10.0, 0.2, 2.5))

    class _StaticSession:
        runtime_type = "claude-code"
        can_steer = True
        session_id = "sid-bill"

        def __init__(self, result: LiveTurnResult) -> None:
            self._result = result

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            return self._result

        async def stop(self) -> None:
            return None

    async def scenario() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path / "rt")

        # Case A: No token breakdown, but runtime reported $0.25 -> must keep $0.25, NOT overwrite with $0.00.
        h_runtime_bill = _make_handle(
            dispatch_id="lw-bill-1",
            seat_key="s1",
            role_kind="work",
            session=_StaticSession(LiveTurnResult(outcome="succeeded", summary="ok", cost_usd=0.25)),
            launch=_make_launch(model="claude-sonnet-5-5", price_fn=pricer, cost_source=CostSource.PROVIDER_PRICE),
            tmp_path=tmp_path,
        )
        pool._handles["lw-bill-1"] = h_runtime_bill
        await pool._run_turn_loop(h_runtime_bill, "p1", 1)

        # Case B: Neither token breakdown nor runtime bill -> cost_usd must stay None (unknown), tokens None.
        h_unknown = _make_handle(
            dispatch_id="lw-bill-2",
            seat_key="s2",
            role_kind="work",
            session=_StaticSession(LiveTurnResult(outcome="failed", summary="disconnected", error="EOF")),
            launch=_make_launch(model="claude-sonnet-5-5", price_fn=pricer, cost_source=CostSource.PROVIDER_PRICE),
            tmp_path=tmp_path,
        )
        pool._handles["lw-bill-2"] = h_unknown
        await pool._run_turn_loop(h_unknown, "p2", 1)

        # Case C: Explicit zero tokens reported -> cost_usd is verified 0.0, tokens are 0.
        h_zero = _make_handle(
            dispatch_id="lw-bill-3",
            seat_key="s3",
            role_kind="work",
            session=_StaticSession(LiveTurnResult(outcome="succeeded", summary="cached", usage_reported=True)),
            launch=_make_launch(model="claude-sonnet-5-5", price_fn=pricer, cost_source=CostSource.PROVIDER_PRICE),
            tmp_path=tmp_path,
        )
        pool._handles["lw-bill-3"] = h_zero
        await pool._run_turn_loop(h_zero, "p3", 1)

        # Case D: Unpriced catalog model with tokens and 0.0 runtime placeholder stays None (unpriced).
        unpriced_pricer = _CompletePricer(ModelPrice())
        h_unpriced = _make_handle(
            dispatch_id="lw-bill-4",
            seat_key="s4",
            role_kind="work",
            session=_StaticSession(
                LiveTurnResult(
                    outcome="succeeded",
                    summary="unpriced",
                    input_tokens=500,
                    output_tokens=100,
                    cost_usd=0.0,
                )
            ),
            launch=_make_launch(model="custom-unpriced", price_fn=unpriced_pricer, cost_source=CostSource.PROVIDER_PRICE),
            tmp_path=tmp_path,
        )
        pool._handles["lw-bill-4"] = h_unpriced
        await pool._run_turn_loop(h_unpriced, "p4", 1)

        recs = list(records.values())
        assert recs[0]["cost_usd"] == pytest.approx(0.25)
        assert recs[0]["input_tokens"] is None
        assert recs[0]["output_tokens"] is None

        assert recs[1]["cost_usd"] is None
        assert recs[1]["input_tokens"] is None
        assert recs[1]["output_tokens"] is None
        cov, _gaps = cost_guard.classify_unpriced_row(recs[1], subscription=False, price_override=pricer)
        assert cov.status is CostStatus.UNKNOWN

        assert recs[2]["cost_usd"] == 0.0
        assert recs[2]["input_tokens"] == 0
        assert recs[2]["output_tokens"] == 0

        assert recs[3]["cost_usd"] is None
        assert recs[3]["input_tokens"] == 500
        assert recs[3]["output_tokens"] == 100

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Context recovery settles first attempt, creates child record, rebinds llmrec
# ---------------------------------------------------------------------------


def test_live_worker_context_recovery_settles_first_attempt_and_binds_new_llmrec_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records: dict[int, dict[str, Any]] = {}
    dispatches = _stub_live_worker_db(monkeypatch, records)

    llmrec_events: list[tuple[str, Any]] = []
    monkeypatch.setattr(llmrec_control, "bind", lambda route_id, rid: llmrec_events.append(("bind", route_id, rid)))
    monkeypatch.setattr(
        llmrec_control,
        "release",
        lambda rid, *, end_route: llmrec_events.append(("release", rid, end_route)),
    )

    from looper.agents import session_continuation

    monkeypatch.setattr(
        session_continuation,
        "build_live_worker_catchup",
        AsyncMock(return_value=SimpleNamespace(prompt="[CATCHUP CONTEXT]")),
    )

    class _Attempt1Session:
        runtime_type = "claude-code"
        can_steer = True
        session_id = "old-sid"

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            return LiveTurnResult(
                outcome="failed",
                summary="session lost",
                error="saved provider session old-sid could not be resumed",
                session_lost=True,
                input_tokens=120,
                output_tokens=10,
                cost_usd=0.05,
            )

        async def stop(self) -> None:
            return None

    class _Attempt2Session:
        runtime_type = "claude-code"
        can_steer = True
        session_id = "new-sid"

        def __init__(self, launch: Any) -> None:
            self._looper_launch = launch
            self._looper_launch_settings = None
            self.seen_prompts: list[str] = []

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            self.seen_prompts.append(prompt)
            return LiveTurnResult(
                outcome="succeeded",
                summary="recovered ok",
                session_id="new-sid",
                input_tokens=200,
                output_tokens=40,
                cost_usd=0.08,
            )

        async def stop(self) -> None:
            return None

    route1 = LlmrecRoute(id="route-attempt-1", url="http://127.0.0.1:9999/r/route-attempt-1", upstream="https://a")
    route2 = LlmrecRoute(id="route-attempt-2", url="http://127.0.0.1:9999/r/route-attempt-2", upstream="https://b")
    rebuilt_launch = _make_launch(model="claude-sonnet-5-5", cost_source=CostSource.RUNTIME, llmrec=route2)
    rebuilt_session = _Attempt2Session(rebuilt_launch)

    async def scenario() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path / "rt")
        pool._build_session = AsyncMock(return_value=rebuilt_session)  # type: ignore[method-assign]
        handle = _make_handle(
            dispatch_id="lw-recover-1",
            seat_key="backend",
            role_kind="work",
            session=_Attempt1Session(),
            launch=_make_launch(model="claude-sonnet-5-5", cost_source=CostSource.RUNTIME, llmrec=route1),
            tmp_path=tmp_path,
            resume_session_id="old-sid",
        )
        pool._handles["lw-recover-1"] = handle

        await pool._run_turn_loop(handle, "original prompt", 1)

        assert len(records) == 2
        r1, r2 = list(records.values())
        assert r1["status"] == "failed"
        assert r1["input_tokens"] == 120
        assert r1["cost_usd"] == pytest.approx(0.05)
        assert r1["input_text"] == "original prompt"

        assert r2["status"] == "completed"
        assert r2["parent_record_id"] == r1["id"]
        assert "[CATCHUP CONTEXT]" in r2["input_text"]
        assert r2["input_tokens"] == 200
        assert r2["cost_usd"] == pytest.approx(0.08)

        assert llmrec_events == [
            ("bind", "route-attempt-1", r1["id"]),
            ("release", r1["id"], False),
            ("bind", "route-attempt-2", r2["id"]),
            ("release", r2["id"], False),
        ]

        row = dispatches["lw-recover-1"]
        assert row["total_input_tokens"] == 320
        assert row["output_tokens"] == 50
        assert row["cost_usd"] == pytest.approx(0.13)
        assert row["wasted_turns"] == 1
        assert row["wasted_cost_usd"] == pytest.approx(0.05)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. Cancelling a recovering Worker never leaves a running llm_record
# ---------------------------------------------------------------------------


def test_live_worker_cancel_during_recovery_retry_settles_all_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records: dict[int, dict[str, Any]] = {}
    _stub_live_worker_db(monkeypatch, records)

    from looper.agents import session_continuation

    monkeypatch.setattr(
        session_continuation,
        "build_live_worker_catchup",
        AsyncMock(return_value=SimpleNamespace(prompt="[CATCHUP]")),
    )

    retry_entered = asyncio.Event()

    class _FailSession:
        runtime_type = "claude-code"
        can_steer = True
        session_id = "old-sid"

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            return LiveTurnResult(outcome="failed", summary="lost", error="lost", session_lost=True)

        async def stop(self) -> None:
            return None

    class _HangingRetrySession:
        runtime_type = "claude-code"
        can_steer = True
        session_id = "new-sid"

        def __init__(self, launch: Any) -> None:
            self._looper_launch = launch
            self._looper_launch_settings = None

        async def run_turn(self, prompt: str, on_event: Any) -> LiveTurnResult:
            retry_entered.set()
            await asyncio.Future()
            return LiveTurnResult()

        async def stop(self) -> None:
            return None

    async def scenario() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path / "rt")
        retry_sess = _HangingRetrySession(_make_launch(model="claude-sonnet-5-5"))
        pool._build_session = AsyncMock(return_value=retry_sess)  # type: ignore[method-assign]
        handle = _make_handle(
            dispatch_id="lw-cancel-1",
            seat_key="backend",
            role_kind="work",
            session=_FailSession(),
            launch=_make_launch(model="claude-sonnet-5-5"),
            tmp_path=tmp_path,
            resume_session_id="old-sid",
        )
        pool._handles["lw-cancel-1"] = handle

        task = asyncio.create_task(pool._run_turn_loop(handle, "do work", 1))
        await asyncio.wait_for(retry_entered.wait(), timeout=2.0)
        task.cancel()
        await task

        assert len(records) == 2
        r1, r2 = list(records.values())
        assert r1["status"] == "failed"
        assert r2["status"] == "interrupted"
        assert all(r["status"] != "running" for r in records.values())

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. Smart Routing open circuit breaker fallback propagates to launcher
# ---------------------------------------------------------------------------


def test_smart_routing_open_circuit_breaker_switches_launcher_off_fast_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prof_fast = "prof-fast"
    prof_deep = "prof-deep"
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    open_circuit = {
        "state": "open",
        "from_profile_id": prof_fast,
        "fallback_profile_id": prof_deep,
        "cooldown_until": past,
    }

    fast_profile_obj = SimpleNamespace(
        id=prof_fast,
        name="Fast Profile",
        runtime=SimpleNamespace(type="claude-code", name="claude-code"),
        provider=SimpleNamespace(id="prov-a", name="prov-a"),
    )
    deep_profile_obj = SimpleNamespace(
        id=prof_deep,
        name="Deep Profile",
        runtime=SimpleNamespace(type="claude-code", name="claude-code"),
        provider=SimpleNamespace(id="prov-a", name="prov-a"),
    )

    from looper.agents import model_uses

    monkeypatch.setattr(db_circuit, "get_active_circuit", AsyncMock(return_value=open_circuit))
    monkeypatch.setattr(db_profiles, "api_keys_set", AsyncMock(return_value=set()))
    monkeypatch.setattr(model_uses, "selection_incompatibilities", lambda *a, **kw: [])
    monkeypatch.setattr(fallback_policy, "load", AsyncMock(return_value=fallback_policy.Mode.ALLOW))

    async def fake_get_profile(pid: str, *, pool: Any = None) -> dict[str, Any] | None:
        if pid == prof_fast:
            return {"id": prof_fast, "name": "Fast Profile"}
        if pid == prof_deep:
            return {"id": prof_deep, "name": "Deep Profile"}
        return None

    monkeypatch.setattr(db_profiles, "get_profile", fake_get_profile)
    monkeypatch.setattr(
        model_uses,
        "_parse_profile",
        lambda row: deep_profile_obj if row["id"] == prof_deep else fast_profile_obj,
    )

    cfg_allow = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        allow_upgrade=True,
        fast_profile_id=prof_fast,
        deep_profile_id=prof_deep,
    )
    cfg_no_upgrade = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        allow_upgrade=False,
        fast_profile_id=prof_fast,
        deep_profile_id=prof_deep,
    )

    async def scenario() -> None:
        ctx = smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-1",
            task_id="task-1",
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=prof_fast,
        )

        # 1. Baseline is degraded fast profile, allow_upgrade=True -> switches_profile=True to prof_deep.
        out = await smart_routing_engine.resolve_smart_route(ctx, config=cfg_allow, baseline_profile=fast_profile_obj)
        assert out.routed is False
        assert out.reason == "circuit_breaker_open"
        assert out.profile_id == prof_deep
        assert out.switches_profile is True
        assert out.fallback_event is not None

        # 2. load_agent_settings applies the circuit fallback profile instead of keeping prof_fast.
        monkeypatch.setattr(agent_setting_layers, "list_layers", AsyncMock(return_value=[]))
        monkeypatch.setattr(smart_routing, "get_config", AsyncMock(return_value=cfg_allow))
        monkeypatch.setattr(agent_settings, "_stored_profile", lambda row: deep_profile_obj if row["id"] == prof_deep else fast_profile_obj)
        monkeypatch.setattr(agent_settings, "_check_profile_settings", AsyncMock(side_effect=lambda s, role, **kw: s))

        loaded = await agent_settings.load_agent_settings(
            agent_settings.AgentType.WORKER,
            project_id="proj-1",
            task_id="task-1",
            profile_id=prof_fast,
            allow_smart_routing=True,
            routing_phase="read_code",
            routing_text="show status",
            routing_is_readonly=True,
        )
        assert loaded.profile.id == prof_deep
        assert loaded.profile_chosen_by == "smart_routing:deep:circuit_breaker_open"
        assert loaded.smart_routing is not None
        assert loaded.smart_routing["profile_switched"] is True
        assert loaded.smart_routing["profile_id"] == prof_deep

        # 3. allow_upgrade=False keeps baseline prof_fast.
        out_blocked = await smart_routing_engine.resolve_smart_route(
            ctx, config=cfg_no_upgrade, baseline_profile=fast_profile_obj
        )
        assert out_blocked.profile_id == prof_fast
        assert out_blocked.switches_profile is False

        # 4. Missing fallback profile fails Stage 6 cleanly and keeps baseline prof_fast.
        monkeypatch.setattr(db_profiles, "get_profile", AsyncMock(return_value=None))
        out_missing = await smart_routing_engine.resolve_smart_route(
            ctx, config=cfg_allow, baseline_profile=fast_profile_obj
        )
        assert out_missing.profile_id == prof_fast
        assert out_missing.reason == "target_profile_missing"
        assert out_missing.switches_profile is False

    asyncio.run(scenario())
