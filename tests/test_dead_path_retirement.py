"""Regression tests for M4 Track A dead-path retirement (legacy memory write paths).

Verifies:
1. ``DigitalEmployeeMaintenanceDaemon`` no longer schedules ``run_scratchpad_tidy_sweep``
   writes into legacy ``manager_scratchpad_entries`` by default.
2. ``SpecialistMemoryDistillService`` short-circuits legacy ``specialist_memories`` writes
   by default and reports ``retired=True``.
3. Legacy tables (``specialist_memories``, ``specialist_memory_revisions``,
   ``manager_scratchpad_entries``) remain intact in schema for read-only history and
   ``bot_memory.converge_legacy`` compatibility.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from looper.agents import digital_employee_daemon as daemon_mod
from looper.agents import specialist_memory_distill as distill_mod
from looper.db import connection
from tests.db_support import DSN, fresh_connection


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def test_digital_employee_daemon_skips_legacy_scratchpad_tidy_by_default(monkeypatch) -> None:
    hb_calls = 0
    tidy_calls = 0

    async def _fake_hb(*, now=None, sla_hours=24.0, manager_ids=None, pool=None):
        nonlocal hb_calls
        hb_calls += 1
        return {"checked": 1, "overdue": 0, "outcome": "heartbeat_ok", "notify": False}

    async def _forbidden_tidy(*args, **kwargs):
        nonlocal tidy_calls
        tidy_calls += 1
        raise AssertionError("legacy scratchpad tidy must not be scheduled by default")

    monkeypatch.setattr(daemon_mod, "run_heartbeat_sweep", _fake_hb)
    monkeypatch.setattr(daemon_mod, "run_scratchpad_tidy_sweep", _forbidden_tidy)

    assert daemon_mod.LEGACY_SCRATCHPAD_TIDY_RETIRED is True
    daemon = daemon_mod.DigitalEmployeeMaintenanceDaemon()
    assert daemon.legacy_scratchpad_tidy is False

    t0 = datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)
    res0 = _run(daemon.run_if_due(0.0, utc_now=t0))
    assert res0["heartbeat"]["outcome"] == "heartbeat_ok"
    assert res0["scratchpad_tidy"] is None

    # Even well past the 24h interval, legacy scratchpad tidy stays retired.
    res1 = _run(daemon.run_if_due(90000.0, utc_now=t0))
    assert res1["heartbeat"]["outcome"] == "heartbeat_ok"
    assert res1["scratchpad_tidy"] is None
    assert hb_calls == 2
    assert tidy_calls == 0


def test_specialist_memory_distill_retires_legacy_writes_by_default() -> None:
    assert distill_mod.LEGACY_SPECIALIST_MEMORY_WRITE_RETIRED is True
    distill_called = False
    commit_called = False

    async def _forbidden_distill(_payload):
        nonlocal distill_called
        distill_called = True
        raise AssertionError("legacy specialist_memories distill must not invoke model by default")

    async def _forbidden_commit(*args, **kwargs):
        nonlocal commit_called
        commit_called = True
        raise AssertionError("legacy specialist_memories commit must not write by default")

    svc = distill_mod.SpecialistMemoryDistillService(
        distill_fn=_forbidden_distill,
        commit_fn=_forbidden_commit,
    )
    job = distill_mod.DistillJob(
        specialist_id="spec-legacy",
        mode="auto",
        base_version=0,
        input_payload=distill_mod.DistillInput(
            specialist_id="spec-legacy",
            previous_sections={},
            source_dispatch_id="disp-retired-1",
        ),
    )

    assert svc.enqueue(job) is False
    assert svc.pending_count() == 0

    outcome = _run(svc.process_job(job))
    assert outcome.status == "skipped"
    assert outcome.reason == "retired_to_bot_memory"
    assert outcome.retired is True
    assert distill_called is False
    assert commit_called is False


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_legacy_tables_remain_present_and_readable_after_ensure_schema() -> None:
    async def _check() -> None:
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            for table in (
                "specialist_memories",
                "specialist_memory_revisions",
                "manager_scratchpad_entries",
                "bot_memories",
                "step_result_receipts",
            ):
                exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
                assert exists is True, f"expected table {table} to remain present"

    _run(_check())
