"""Unit tests for the Autonomous Digital Employee Maintenance Daemon (Wave 9-C).

Covers:
- Active manager discovery and DB-failure fallback;
- Quiet ``HEARTBEAT_OK`` fast-path vs overdue SLA breach audit recording;
- 24h deterministic zero-tool scratchpad Tidy-up with undoable batch and zero
  redundant writes when already clean;
- Independent 15m / 24h monotonic timer gating in ``DigitalEmployeeMaintenanceDaemon``;
- ``LedgerReconciler`` loop wiring, independence from ``ledger.enabled()``,
  exception resilience, and clean cancellation.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents import digital_employee_daemon as daemon_mod
from looper.agents import ledger_reconciler, trust_graduation
from looper.db import digital_employee_autonomy as db_autonomy
from looper.db import employee_collab_and_connectors as db_collab
from looper.db import ledger as db_ledger
from looper.db import managers as db_managers
from looper.db.connection import PoolNotInitializedError


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. Active Manager Discovery
# ---------------------------------------------------------------------------


def test_active_manager_ids_deduplicates_and_filters_disabled(monkeypatch):
    async def _list_managers(*, include_deleted=False, pool=None):
        return [
            {"id": "manager", "enabled": True},
            {"id": "manager-ops", "enabled": True},
            {"id": "manager-disabled", "enabled": False},
            {"id": "manager-ops", "enabled": True},
            {"id": "manager-qa", "enabled": True},
        ]

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    assert _run(daemon_mod._active_manager_ids()) == ["manager", "manager-ops", "manager-qa"]


def test_active_manager_ids_falls_back_to_default_on_db_error(monkeypatch):
    async def _boom(*, include_deleted=False, pool=None):
        raise PoolNotInitializedError("pool not initialized")

    monkeypatch.setattr(db_managers, "list_managers", _boom)
    assert _run(daemon_mod._active_manager_ids()) == ["manager"]


# ---------------------------------------------------------------------------
# 2. Quiet HEARTBEAT_OK Fast-Path vs Overdue SLA Breach Audit Recording
# ---------------------------------------------------------------------------


def test_heartbeat_sweep_silent_fast_path_on_heartbeat_ok(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    audit_calls: list[dict[str, Any]] = []

    async def _list_managers(*, include_deleted=False, pool=None):
        return [{"id": "manager", "enabled": True}, {"id": "manager-ops", "enabled": True}]

    async def _list_items(*, status="open", manager_id=None, limit=50, db=None):
        if manager_id == "manager":
            return (
                [
                    {
                        "id": "L-0001",
                        "owner": "user",
                        "title": "Fresh open work",
                        "status": "open",
                        "updated_at": (now - timedelta(hours=2)).isoformat(),
                    }
                ],
                0,
            )
        return (
            [
                {
                    "id": "L-0002",
                    "owner": "manager:manager-ops",
                    "title": "Upcoming deadline",
                    "status": "waiting_external",
                    "due_at": (now + timedelta(hours=8)).isoformat(),
                    "updated_at": (now - timedelta(hours=40)).isoformat(),
                }
            ],
            0,
        )

    async def _record_run(**kwargs):
        audit_calls.append(kwargs)
        return {"run_id": f"hb-{len(audit_calls)}"}

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    monkeypatch.setattr(db_ledger, "list_items", _list_items)
    monkeypatch.setattr(db_collab, "record_ledger_heartbeat_run", _record_run)

    result = _run(daemon_mod.run_heartbeat_sweep(now=now))
    assert result["checked"] == 2
    assert result["overdue"] == 0
    assert result["outcome"] == "heartbeat_ok"
    assert result["notify"] is False
    assert result["escalated"] == []
    assert result["run_ids"] == []
    # Silent fast-path: zero idle audit writes to ledger_heartbeat_runs.
    assert audit_calls == []


def test_heartbeat_sweep_records_audit_only_for_overdue_managers(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    audit_calls: list[dict[str, Any]] = []

    async def _list_managers(*, include_deleted=False, pool=None):
        return [{"id": "manager", "enabled": True}, {"id": "manager-ops", "enabled": True}]

    async def _list_items(*, status="open", manager_id=None, limit=50, db=None):
        if manager_id == "manager":
            return (
                [
                    {
                        "id": "L-0010",
                        "owner": "user",
                        "title": "Healthy commitment",
                        "status": "open",
                        "updated_at": (now - timedelta(hours=1)).isoformat(),
                    }
                ],
                0,
            )
        return (
            [
                {
                    "id": "L-0011",
                    "owner": "manager:manager-ops",
                    "title": "Blocked release past due",
                    "status": "blocked",
                    "due_at": (now - timedelta(hours=30)).isoformat(),
                    "updated_at": (now - timedelta(hours=60)).isoformat(),
                },
                {
                    "id": "L-0012",
                    "owner": "manager:manager-ops",
                    "title": "Stale open task past SLA",
                    "status": "open",
                    "updated_at": (now - timedelta(hours=28)).isoformat(),
                },
            ],
            0,
        )

    async def _record_run(**kwargs):
        audit_calls.append(kwargs)
        return {"run_id": f"hb-audit-{len(audit_calls)}"}

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    monkeypatch.setattr(db_ledger, "list_items", _list_items)
    monkeypatch.setattr(db_collab, "record_ledger_heartbeat_run", _record_run)

    result = _run(daemon_mod.run_heartbeat_sweep(now=now))
    assert result["checked"] == 3
    assert result["overdue"] == 2
    assert result["outcome"] == "escalated"
    assert result["notify"] is True
    assert result["run_ids"] == ["hb-audit-1"]
    assert [item["item_id"] for item in result["escalated"]] == ["L-0011", "L-0012"]

    # Only the breaching manager persisted an audit run; the healthy manager stayed silent.
    assert len(audit_calls) == 1
    recorded = audit_calls[0]
    assert recorded["manager_id"] == "manager-ops"
    assert recorded["outcome"] == "ESCALATED"
    assert recorded["due_count"] == 2
    assert recorded["escalated_count"] == 2
    assert recorded["details"]["source"] == "autonomous_daemon"
    assert recorded["details"]["notify"] is True


def test_heartbeat_sweep_isolates_single_manager_failure(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    audit_calls: list[dict[str, Any]] = []

    async def _list_managers(*, include_deleted=False, pool=None):
        return [{"id": "manager", "enabled": True}, {"id": "manager-ops", "enabled": True}]

    async def _list_items(*, status="open", manager_id=None, limit=50, db=None):
        if manager_id == "manager":
            raise RuntimeError("transient query failure")
        return (
            [
                {
                    "id": "L-0020",
                    "owner": "manager:manager-ops",
                    "title": "Overdue item",
                    "status": "open",
                    "due_at": (now - timedelta(hours=5)).isoformat(),
                }
            ],
            0,
        )

    async def _record_run(**kwargs):
        audit_calls.append(kwargs)
        return {"run_id": "hb-isolated-1"}

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    monkeypatch.setattr(db_ledger, "list_items", _list_items)
    monkeypatch.setattr(db_collab, "record_ledger_heartbeat_run", _record_run)

    result = _run(daemon_mod.run_heartbeat_sweep(now=now))
    assert result["checked"] == 1
    assert result["overdue"] == 1
    assert result["outcome"] == "escalated"
    assert len(audit_calls) == 1


def test_heartbeat_sweep_ignores_inactive_task_sources_and_keeps_active_overdue(monkeypatch):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    audit_calls: list[dict[str, Any]] = []

    async def _list_managers(*, include_deleted=False, pool=None):
        return [{"id": "manager", "enabled": True}]

    # Historical failed/stopped/init/draft task-sourced items still carry ledger status="open",
    # but they are not active running commitments and must not trigger overdue escalation spam.
    items_only_inactive = [
        {
            "id": "L-1001",
            "status": "open",
            "title": "Historical failed task",
            "source": {"kind": "task", "ref": "task-failed-1", "state": "failed"},
            "updated_at": (now - timedelta(days=4)).isoformat(),
        },
        {
            "id": "L-1002",
            "status": "open",
            "title": "Historical stopped task",
            "source": {"kind": "task", "ref": "task-stopped-1", "state": "stopped"},
            "updated_at": (now - timedelta(days=6)).isoformat(),
        },
        {
            "id": "L-1003",
            "status": "open",
            "title": "Unstarted ready task",
            "source": {"kind": "task", "ref": "task-init-1", "state": "init"},
            "updated_at": (now - timedelta(days=5)).isoformat(),
        },
        {
            "id": "L-1004",
            "status": "open",
            "title": "Draft task",
            "source": {"kind": "task", "ref": "task-draft-1", "state": "draft"},
            "updated_at": (now - timedelta(days=5)).isoformat(),
        },
        {
            "id": "L-1005",
            "status": "open",
            "title": "Fresh executing task",
            "source": {"kind": "task", "ref": "task-exec-1", "state": "executing"},
            "updated_at": (now - timedelta(minutes=10)).isoformat(),
        },
    ]

    async def _list_items_inactive(*, status="open", manager_id=None, limit=50, db=None):
        return (items_only_inactive, 0)

    async def _record_run(**kwargs):
        audit_calls.append(kwargs)
        return {"run_id": f"hb-reg-{len(audit_calls)}"}

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    monkeypatch.setattr(db_ledger, "list_items", _list_items_inactive)
    monkeypatch.setattr(db_collab, "record_ledger_heartbeat_run", _record_run)

    res_ok = _run(daemon_mod.run_heartbeat_sweep(now=now))
    assert res_ok["checked"] == 1
    assert res_ok["overdue"] == 0
    assert res_ok["outcome"] == "heartbeat_ok"
    assert audit_calls == []

    # Genuine active overdue tasks (executing/waiting) and own open items still escalate.
    items_with_real_overdue = items_only_inactive + [
        {
            "id": "L-1006",
            "status": "open",
            "title": "Stuck executing task past SLA",
            "source": {"kind": "task", "ref": "task-exec-stuck", "state": "executing"},
            "updated_at": (now - timedelta(hours=30)).isoformat(),
        },
        {
            "id": "L-1007",
            "status": "open",
            "title": "Own open commitment past SLA",
            "source": None,
            "updated_at": (now - timedelta(hours=36)).isoformat(),
        },
    ]

    async def _list_items_mixed(*, status="open", manager_id=None, limit=50, db=None):
        return (items_with_real_overdue, 0)

    monkeypatch.setattr(db_ledger, "list_items", _list_items_mixed)
    seen: dict[str, frozenset[str]] = {}
    res_esc = _run(daemon_mod.run_heartbeat_sweep(now=now, seen_fingerprints=seen))
    assert res_esc["checked"] == 3
    assert res_esc["overdue"] == 2
    assert res_esc["outcome"] == "escalated"
    assert {item["item_id"] for item in res_esc["escalated"]} == {"L-1006", "L-1007"}
    assert len(audit_calls) == 1

    # When one overdue item resolves and only an already-escalated item remains, suppress re-escalation.
    async def _list_items_shrunk(*, status="open", manager_id=None, limit=50, db=None):
        return (items_with_real_overdue[:-1], 0)

    monkeypatch.setattr(db_ledger, "list_items", _list_items_shrunk)
    res_suppressed = _run(daemon_mod.run_heartbeat_sweep(now=now, seen_fingerprints=seen))
    assert res_suppressed["overdue"] == 1
    assert res_suppressed["managers"][0]["suppressed"] is True
    assert len(audit_calls) == 1

    # When a brand-new overdue item appears, escalate immediately.
    async def _list_items_new(*, status="open", manager_id=None, limit=50, db=None):
        return (
            items_with_real_overdue[:-1]
            + [
                {
                    "id": "L-1008",
                    "status": "open",
                    "title": "New waiting task past SLA",
                    "source": {"kind": "task", "ref": "task-wait-new", "state": "waiting"},
                    "updated_at": (now - timedelta(hours=26)).isoformat(),
                }
            ],
            0,
        )

    monkeypatch.setattr(db_ledger, "list_items", _list_items_new)
    res_new = _run(daemon_mod.run_heartbeat_sweep(now=now, seen_fingerprints=seen))
    assert res_new["overdue"] == 2
    assert res_new["managers"][0].get("suppressed") is not True
    assert len(audit_calls) == 2


# ---------------------------------------------------------------------------
# 3. 24h Zero-Tool Scratchpad Tidy with Undoable Batch & Zero Redundant Writes
# ---------------------------------------------------------------------------


def test_scratchpad_tidy_sweep_compacts_only_changed_and_supports_undo(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    store: dict[str, list[dict[str, Any]]] = {
        "manager": [
            {
                "entry_id": "sp-pinned",
                "manager_id": "manager",
                "key": "release-checklist",
                "content": "Pinned reminder",
                "pinned": True,
                "archived": False,
                "tidy_batch_id": None,
                "updated_at": (now - timedelta(days=90)).isoformat(),
            },
            {
                "entry_id": "sp-dup-new",
                "manager_id": "manager",
                "key": "ci-status",
                "content": "Latest status",
                "pinned": False,
                "archived": False,
                "tidy_batch_id": None,
                "updated_at": (now - timedelta(hours=1)).isoformat(),
            },
            {
                "entry_id": "sp-dup-old",
                "manager_id": "manager",
                "key": "ci-status",
                "content": "Older duplicate status",
                "pinned": False,
                "archived": False,
                "tidy_batch_id": None,
                "updated_at": (now - timedelta(hours=6)).isoformat(),
            },
            {
                "entry_id": "sp-stale",
                "manager_id": "manager",
                "key": "old-note",
                "content": "Expired scratch note",
                "pinned": False,
                "archived": False,
                "tidy_batch_id": None,
                "updated_at": (now - timedelta(days=30)).isoformat(),
            },
        ],
        "manager-clean": [
            {
                "entry_id": "sp-fresh",
                "manager_id": "manager-clean",
                "key": "active-work",
                "content": "Fresh note",
                "pinned": False,
                "archived": False,
                "tidy_batch_id": None,
                "updated_at": (now - timedelta(hours=2)).isoformat(),
            }
        ],
        "manager-empty": [],
    }
    apply_calls: list[tuple[str, tuple[str, ...], str]] = []

    async def _list_managers(*, include_deleted=False, pool=None):
        return [
            {"id": "manager", "enabled": True},
            {"id": "manager-clean", "enabled": True},
            {"id": "manager-empty", "enabled": True},
        ]

    async def _list_entries(manager_id, *, include_archived=False, pool=None):
        rows = store.get(manager_id, [])
        return [dict(r) for r in rows if include_archived or not r["archived"]]

    async def _apply_batch(manager_id, entry_ids, tidy_batch_id, *, pool=None):
        apply_calls.append((manager_id, tuple(entry_ids), tidy_batch_id))
        archived: list[dict[str, Any]] = []
        id_set = set(entry_ids)
        for row in store.get(manager_id, []):
            if row["entry_id"] in id_set and not row["pinned"] and not row["archived"]:
                row["archived"] = True
                row["tidy_batch_id"] = tidy_batch_id
                archived.append(dict(row))
        return archived

    async def _undo_batch(tidy_batch_id, *, manager_id=None, pool=None):
        restored: list[dict[str, Any]] = []
        for mid, rows in store.items():
            if manager_id is not None and mid != manager_id:
                continue
            for row in rows:
                if row["archived"] and row["tidy_batch_id"] == tidy_batch_id:
                    row["archived"] = False
                    row["tidy_batch_id"] = None
                    restored.append(dict(row))
        return restored

    monkeypatch.setattr(db_managers, "list_managers", _list_managers)
    monkeypatch.setattr(db_autonomy, "list_scratchpad_entries", _list_entries)
    monkeypatch.setattr(db_autonomy, "apply_scratchpad_tidy_batch", _apply_batch)
    monkeypatch.setattr(db_autonomy, "undo_scratchpad_tidy_batch", _undo_batch)

    first = _run(daemon_mod.run_scratchpad_tidy_sweep(now=now))
    assert first["checked"] == 3
    assert first["compacted"] == 1
    assert first["archived_entries"] == 2
    assert len(first["managers"]) == 1
    summary = first["managers"][0]
    assert summary["manager_id"] == "manager"
    assert set(summary["archive_entry_ids"]) == {"sp-dup-old", "sp-stale"}
    assert summary["reasons"] == {"sp-dup-old": "duplicate_key", "sp-stale": "stale"}
    # Only the manager that actually needed compaction triggered a DB write.
    assert len(apply_calls) == 1
    assert apply_calls[0][0] == "manager"
    # Pinned entry was never archived despite being 90 days old.
    pinned_row = next(r for r in store["manager"] if r["entry_id"] == "sp-pinned")
    assert pinned_row["archived"] is False

    # Second sweep immediately afterward: already tidy -> zero DB writes!
    second = _run(daemon_mod.run_scratchpad_tidy_sweep(now=now))
    assert second["checked"] == 3
    assert second["compacted"] == 0
    assert second["archived_entries"] == 0
    assert second["managers"] == []
    assert len(apply_calls) == 1

    # Undo batch restores all archived entries cleanly.
    undone = _run(trust_graduation.undo_tidy_batch(summary["batch_id"], manager_id="manager"))
    assert undone["restored_count"] == 2
    assert set(undone["restored_entry_ids"]) == {"sp-dup-old", "sp-stale"}
    assert all(not r["archived"] for r in store["manager"])


# ---------------------------------------------------------------------------
# 4. Independent Monotonic Timer Gating & Pool-Unavailable Handling
# ---------------------------------------------------------------------------


def test_daemon_independent_timer_gating(monkeypatch):
    hb_calls: list[datetime | None] = []
    tidy_calls: list[datetime | None] = []

    async def _fake_hb(*, now=None, sla_hours=24.0, manager_ids=None, pool=None):
        hb_calls.append(now)
        return {"checked": 1, "overdue": 0, "outcome": "heartbeat_ok", "notify": False}

    async def _fake_tidy(*, now=None, max_active=50, stale_days=14, manager_ids=None, pool=None):
        tidy_calls.append(now)
        return {"checked": 1, "compacted": 0, "archived_entries": 0, "managers": []}

    monkeypatch.setattr(daemon_mod, "run_heartbeat_sweep", _fake_hb)
    monkeypatch.setattr(daemon_mod, "run_scratchpad_tidy_sweep", _fake_tidy)

    daemon = daemon_mod.DigitalEmployeeMaintenanceDaemon(legacy_scratchpad_tidy=True)
    assert daemon.heartbeat_interval == 900.0
    assert daemon.tidy_interval == 86400.0

    t0 = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)

    # First run: both sweeps are due immediately.
    r0 = _run(daemon.run_if_due(0.0, utc_now=t0))
    assert r0["heartbeat"]["outcome"] == "heartbeat_ok"
    assert r0["scratchpad_tidy"]["checked"] == 1
    assert len(hb_calls) == 1 and len(tidy_calls) == 1

    # Before 15m: neither runs.
    r1 = _run(daemon.run_if_due(899.0, utc_now=t0 + timedelta(seconds=899)))
    assert r1 == {"heartbeat": None, "scratchpad_tidy": None}
    assert len(hb_calls) == 1 and len(tidy_calls) == 1

    # At 15m: ONLY heartbeat runs; tidy stays gated until 24h.
    r2 = _run(daemon.run_if_due(900.0, utc_now=t0 + timedelta(seconds=900)))
    assert r2["heartbeat"] is not None
    assert r2["scratchpad_tidy"] is None
    assert len(hb_calls) == 2 and len(tidy_calls) == 1

    # At 30m: ONLY heartbeat runs again.
    r3 = _run(daemon.run_if_due(1800.0, utc_now=t0 + timedelta(seconds=1800)))
    assert r3["heartbeat"] is not None
    assert r3["scratchpad_tidy"] is None
    assert len(hb_calls) == 3 and len(tidy_calls) == 1

    # Just before 24h (86399s): heartbeat runs (86399 - 1800 >= 900), tidy still gated.
    r4 = _run(daemon.run_if_due(86399.0, utc_now=t0 + timedelta(seconds=86399)))
    assert r4["heartbeat"] is not None
    assert r4["scratchpad_tidy"] is None
    assert len(hb_calls) == 4 and len(tidy_calls) == 1

    # At 24h (86400s): tidy runs now (86400 - 0 >= 86400), heartbeat NOT due (only 1s since 86399).
    r5 = _run(daemon.run_if_due(86400.0, utc_now=t0 + timedelta(seconds=86400)))
    assert r5["heartbeat"] is None
    assert r5["scratchpad_tidy"] is not None
    assert len(hb_calls) == 4 and len(tidy_calls) == 2


def test_daemon_handles_uninitialized_db_pool_quietly_at_debug(monkeypatch, caplog):
    async def _no_pool(*args, **kwargs):
        raise PoolNotInitializedError("database pool not initialised")

    monkeypatch.setattr(db_managers, "list_managers", _no_pool)
    monkeypatch.setattr(db_ledger, "list_items", _no_pool)
    monkeypatch.setattr(db_autonomy, "list_scratchpad_entries", _no_pool)

    daemon = daemon_mod.DigitalEmployeeMaintenanceDaemon()
    with caplog.at_level(logging.DEBUG, logger=daemon_mod.logger.name):
        res = _run(daemon.run_if_due(0.0))

    assert res == {"heartbeat": None, "scratchpad_tidy": None}
    assert not any(rec.levelno >= logging.WARNING for rec in caplog.records)
    assert any(rec.levelno == logging.DEBUG and "pool unavailable" in rec.message for rec in caplog.records)


def test_daemon_isolates_heartbeat_error_so_tidy_still_runs(monkeypatch):
    tidy_ran = False

    async def _failing_hb(*args, **kwargs):
        raise RuntimeError("unexpected heartbeat failure")

    async def _ok_tidy(*args, **kwargs):
        nonlocal tidy_ran
        tidy_ran = True
        return {"checked": 2, "compacted": 1, "archived_entries": 3, "managers": []}

    monkeypatch.setattr(daemon_mod, "run_heartbeat_sweep", _failing_hb)
    monkeypatch.setattr(daemon_mod, "run_scratchpad_tidy_sweep", _ok_tidy)

    daemon = daemon_mod.DigitalEmployeeMaintenanceDaemon(legacy_scratchpad_tidy=True)
    res = _run(daemon.run_if_due(0.0))
    assert res["heartbeat"] is None
    assert res["scratchpad_tidy"]["compacted"] == 1
    assert tidy_ran is True


def test_daemon_rejects_non_positive_intervals():
    with pytest.raises(ValueError, match="heartbeat_interval"):
        daemon_mod.DigitalEmployeeMaintenanceDaemon(heartbeat_interval=0)
    with pytest.raises(ValueError, match="tidy_interval"):
        daemon_mod.DigitalEmployeeMaintenanceDaemon(tidy_interval=-1)
    with pytest.raises(ValueError, match="sweep_timeout"):
        daemon_mod.DigitalEmployeeMaintenanceDaemon(sweep_timeout=0)


# ---------------------------------------------------------------------------
# 5. LedgerReconciler Integration & Resilience
# ---------------------------------------------------------------------------


def test_ledger_reconciler_runs_maintenance_even_when_ledger_disabled_and_survives_errors(monkeypatch):
    async def _disabled():
        return False

    monkeypatch.setattr(db_ledger, "enabled", _disabled)

    reconcile_calls = 0
    maintenance_calls = 0
    second_tick_done = asyncio.Event()

    class _FlakyMaintenance(daemon_mod.DigitalEmployeeMaintenanceDaemon):
        async def run_if_due(self, mono_now=None, *, utc_now=None, pool=None):
            nonlocal maintenance_calls
            maintenance_calls += 1
            if maintenance_calls == 1:
                raise RuntimeError("maintenance boom on first tick")
            second_tick_done.set()
            return {"heartbeat": {"outcome": "heartbeat_ok", "checked": 0, "overdue": 0}, "scratchpad_tidy": None}

    async def _fake_reconcile():
        nonlocal reconcile_calls
        reconcile_calls += 1
        return 0

    monkeypatch.setattr(db_ledger, "reconcile", _fake_reconcile)

    async def _exercise():
        reconciler = ledger_reconciler.LedgerReconciler(tick=0.01, maintenance=_FlakyMaintenance())
        # run_once() return contract remains untouched (None when ledger is off) and never invokes maintenance.
        assert await reconciler.run_once(0.0) is None
        assert maintenance_calls == 0

        await reconciler.start()
        try:
            async with asyncio.timeout(2.0):
                await second_tick_done.wait()
        finally:
            await reconciler.stop()

    _run(_exercise())
    assert reconcile_calls == 0  # ledger was disabled
    assert maintenance_calls >= 2  # loop survived the first-tick exception and kept ticking


def test_ledger_reconciler_default_wires_maintenance_daemon():
    reconciler = ledger_reconciler.LedgerReconciler()
    assert isinstance(reconciler._maintenance, daemon_mod.DigitalEmployeeMaintenanceDaemon)


def test_daemon_and_reconciler_respect_timeout_and_rfc0001_hygiene():
    import ast

    for module in (daemon_mod, ledger_reconciler):
        source = Path(module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr != "wait_for"
            elif isinstance(node, ast.Name):
                assert node.id != "wait_for"
        for forbidden in ("claude-", "gpt-", "gemini-", "anthropic", "openai"):
            assert forbidden not in source.lower()
