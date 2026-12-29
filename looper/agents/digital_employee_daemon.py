"""Autonomous Digital Employee Maintenance Daemon (zero-LLM background upkeep).

Runs two deterministic maintenance sweeps on independent monotonic timers:

1. **Quiet ``HEARTBEAT_OK`` Work-Ledger SLA Patrol** (every 15 minutes):
   evaluates open commitments across active Digital Employees using
   :mod:`looper.agents.ledger_heartbeat`. When zero items breach their deadline
   or SLA, takes a silent fast-path (zero notifications, zero audit-row spam).
   When overdue items exist, persists a structured audit record via
   ``db_collab.record_ledger_heartbeat_run``.
2. **Zero-Tool Working-Scratchpad Tidy-up** (every 24 hours):
   runs deterministic :func:`looper.agents.trust_graduation.plan_scratchpad_tidy`
   on each active Digital Employee's ephemeral scratchpad and applies an
   undoable archival batch (``tidy_batch_id``) ONLY when entries actually need
   compaction, avoiding redundant DB writes and never touching authoritative
   vault notes or Playbooks.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from ..db import digital_employee_autonomy as db_autonomy
from ..db import employee_collab_and_connectors as db_collab
from ..db import ledger as db_ledger
from ..db import managers as db_managers
from ..db.connection import PoolFencedError, PoolNotInitializedError
from . import ledger_heartbeat, trust_graduation

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 900.0  # 15 minutes
SCRATCHPAD_TIDY_INTERVAL_SECONDS = 86400.0  # 24 hours
DEFAULT_SWEEP_TIMEOUT_SECONDS = 30.0

_POOL_UNAVAILABLE = (PoolNotInitializedError, PoolFencedError)


def _normalize_utc(now: datetime | None) -> datetime:
    current = datetime.now(timezone.utc) if now is None else now
    return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)


async def _active_manager_ids(*, pool=None) -> list[str]:
    """Return ``['manager']`` plus enabled Manager IDs, deduplicated in order.

    Falls back gracefully to ``['manager']`` if querying ``managers`` fails.
    """
    ids: list[str] = [db_managers.DEFAULT_MANAGER_ID]
    seen: set[str] = {db_managers.DEFAULT_MANAGER_ID}
    try:
        rows = await db_managers.list_managers(pool=pool)
    except asyncio.CancelledError:
        raise
    except _POOL_UNAVAILABLE:
        logger.debug("digital employee daemon: database pool unavailable while listing managers")
        return ids
    except Exception:
        logger.debug("digital employee daemon: failed to list managers; falling back to default", exc_info=True)
        return ids

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if not row.get("enabled", True):
            continue
        mid = str(row.get("id") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            ids.append(mid)
    return ids


async def run_heartbeat_sweep(
    *,
    now: datetime | None = None,
    sla_hours: float = ledger_heartbeat.DEFAULT_SLA_HOURS,
    manager_ids: Sequence[str] | None = None,
    seen_fingerprints: dict[str, frozenset[str]] | None = None,
    pool=None,
) -> dict[str, Any]:
    """Run deterministic, zero-LLM Work-Ledger SLA patrol for active Digital Employees.

    - On ``HEARTBEAT_OK`` (0 overdue commitments): takes the silent fast-path
      (no spam notification, no idle audit-row write) and returns
      ``{"checked": N, "overdue": 0, "outcome": "heartbeat_ok", ...}``.
    - On overdue/SLA-breached commitments: persists a structured audit run via
      ``db_collab.record_ledger_heartbeat_run`` and returns an ``"escalated"``
      summary.
    """
    current_now = _normalize_utc(now)
    targets = list(manager_ids) if manager_ids is not None else await _active_manager_ids(pool=pool)

    total_checked = 0
    total_overdue = 0
    all_escalated: list[dict[str, Any]] = []
    run_ids: list[str] = []
    manager_summaries: list[dict[str, Any]] = []

    for mgr_id in targets:
        try:
            ledger_items, _ = await db_ledger.list_items(
                status="open",
                manager_id=mgr_id,
                limit=db_ledger.LIST_MAX,
                db=pool,
            )
            res = ledger_heartbeat.evaluate_ledger_heartbeat(
                ledger_items,
                now=current_now,
                sla_hours=sla_hours,
            )
        except asyncio.CancelledError:
            raise
        except _POOL_UNAVAILABLE:
            raise
        except Exception:
            logger.warning(
                "digital employee heartbeat failed for manager=%s; skipping",
                mgr_id,
                exc_info=True,
            )
            continue

        total_checked += res.scanned_count
        if res.outcome is ledger_heartbeat.HeartbeatOutcome.HEARTBEAT_OK:
            if seen_fingerprints is not None:
                seen_fingerprints.pop(mgr_id, None)
            logger.debug(
                "digital employee heartbeat ok: manager=%s checked=%d",
                mgr_id,
                res.scanned_count,
            )
            manager_summaries.append({
                "manager_id": mgr_id,
                "checked": res.scanned_count,
                "overdue": 0,
                "outcome": "heartbeat_ok",
                "run_id": None,
            })
            continue

        escalated_dicts = [item.to_dict() for item in res.escalated]
        total_overdue += res.due_count
        all_escalated.extend(escalated_dicts)

        fingerprint = frozenset(
            str(d.get("item_id") or d.get("id") or d.get("title") or "")
            for d in escalated_dicts
        )
        prev_seen = seen_fingerprints.get(mgr_id) if seen_fingerprints is not None else None
        if prev_seen is not None and fingerprint <= prev_seen:
            seen_fingerprints[mgr_id] = fingerprint
            logger.debug(
                "digital employee heartbeat unchanged escalation: manager=%s checked=%d overdue=%d",
                mgr_id,
                res.scanned_count,
                res.due_count,
            )
            manager_summaries.append({
                "manager_id": mgr_id,
                "checked": res.scanned_count,
                "overdue": res.due_count,
                "outcome": "escalated",
                "suppressed": True,
                "run_id": None,
            })
            continue
        if seen_fingerprints is not None:
            seen_fingerprints[mgr_id] = fingerprint

        run_id: str | None = None
        try:
            run_record = await db_collab.record_ledger_heartbeat_run(
                manager_id=mgr_id,
                checked_at=current_now,
                due_count=res.due_count,
                escalated_count=res.escalated_count,
                outcome=res.outcome.value,
                details={
                    "source": "autonomous_daemon",
                    "scanned_count": res.scanned_count,
                    "sla_hours": res.sla_hours,
                    "notify": res.notify,
                    "escalated": escalated_dicts,
                },
                pool=pool,
            )
            if isinstance(run_record, Mapping) and run_record.get("run_id"):
                run_id = str(run_record["run_id"])
                run_ids.append(run_id)
        except asyncio.CancelledError:
            raise
        except _POOL_UNAVAILABLE:
            raise
        except Exception:
            logger.warning(
                "digital employee heartbeat audit write failed for manager=%s",
                mgr_id,
                exc_info=True,
            )

        logger.warning(
            "digital employee heartbeat escalated: manager=%s checked=%d overdue=%d run_id=%s",
            mgr_id,
            res.scanned_count,
            res.due_count,
            run_id,
        )
        manager_summaries.append({
            "manager_id": mgr_id,
            "checked": res.scanned_count,
            "overdue": res.due_count,
            "outcome": "escalated",
            "run_id": run_id,
        })

    if total_overdue == 0:
        return {
            "checked": total_checked,
            "overdue": 0,
            "outcome": "heartbeat_ok",
            "notify": False,
            "escalated": [],
            "run_ids": [],
            "managers": manager_summaries,
        }

    return {
        "checked": total_checked,
        "overdue": total_overdue,
        "outcome": "escalated",
        "notify": True,
        "escalated": all_escalated,
        "run_ids": run_ids,
        "managers": manager_summaries,
    }


async def run_scratchpad_tidy_sweep(
    *,
    now: datetime | None = None,
    max_active: int = trust_graduation.DEFAULT_SCRATCHPAD_MAX_ACTIVE,
    stale_days: int = trust_graduation.DEFAULT_SCRATCHPAD_STALE_DAYS,
    manager_ids: Sequence[str] | None = None,
    pool=None,
) -> dict[str, Any]:
    """Run deterministic, zero-tool scratchpad Tidy-up across active Digital Employees.

    Uses the same ``manager_scratchpad_entries`` storage and undoable
    ``tidy_batch_id`` mechanism as ``digital_employees.scratchpad_tidy``:
    - Pinned entries are never archived.
    - Performs zero DB writes for empty or already-tidy scratchpads.
    - Returns ``{"checked": N, "compacted": M, "archived_entries": K, "managers": [...]}``.
    """
    current_now = _normalize_utc(now)
    targets = list(manager_ids) if manager_ids is not None else await _active_manager_ids(pool=pool)

    checked = 0
    compacted = 0
    archived_entries = 0
    compacted_managers: list[dict[str, Any]] = []

    for mgr_id in targets:
        try:
            entries = await db_autonomy.list_scratchpad_entries(
                mgr_id,
                include_archived=False,
                pool=pool,
            )
        except asyncio.CancelledError:
            raise
        except _POOL_UNAVAILABLE:
            raise
        except Exception:
            logger.warning(
                "digital employee scratchpad read failed for manager=%s; skipping",
                mgr_id,
                exc_info=True,
            )
            continue

        checked += 1
        if not entries:
            continue

        plan = trust_graduation.plan_scratchpad_tidy(
            entries,
            max_active=max_active,
            stale_days=stale_days,
            now=current_now,
        )
        if not plan.archive_entry_ids:
            continue

        try:
            archived_rows = await db_autonomy.apply_scratchpad_tidy_batch(
                mgr_id,
                plan.archive_entry_ids,
                plan.batch_id,
                pool=pool,
            )
        except asyncio.CancelledError:
            raise
        except _POOL_UNAVAILABLE:
            raise
        except Exception:
            logger.warning(
                "digital employee scratchpad tidy write failed for manager=%s",
                mgr_id,
                exc_info=True,
            )
            continue

        if archived_rows:
            compacted += 1
            archived_count = len(archived_rows)
            archived_entries += archived_count
            logger.info(
                "digital employee scratchpad tidied: manager=%s batch_id=%s archived=%d active_after=%d",
                mgr_id,
                plan.batch_id,
                archived_count,
                max(0, plan.total_active_before - archived_count),
            )
            compacted_managers.append({
                "manager_id": mgr_id,
                "batch_id": plan.batch_id,
                "archived_count": archived_count,
                "archive_entry_ids": [str(row["entry_id"]) for row in archived_rows],
                "total_active_before": plan.total_active_before,
                "total_active_after": max(0, plan.total_active_before - archived_count),
                "reasons": dict(plan.reasons),
            })

    return {
        "checked": checked,
        "compacted": compacted,
        "archived_entries": archived_entries,
        "managers": compacted_managers,
    }


# Automatic periodic writes back into legacy ``manager_scratchpad_entries`` are retired in M4 Track A;
# operational memory upkeep is owned by ``bot_memory_tidy.py`` on the 4-tier ``bot_memories`` store.
LEGACY_SCRATCHPAD_TIDY_RETIRED = True


class DigitalEmployeeMaintenanceDaemon:
    """Periodic coordinator for autonomous Digital Employee upkeep.

    Holds the monotonic timer for the 15-minute Work-Ledger SLA patrol. Legacy
    ``manager_scratchpad_entries`` periodic tidy-up is retired by default
    (``legacy_scratchpad_tidy=False``) in favor of ``bot_memory_tidy.py``.
    Runs independently of ``ledger.enabled()`` and isolates DB/sweep failures so
    callers (such as ``LedgerReconciler._loop``) are never disrupted.
    """

    def __init__(
        self,
        *,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
        tidy_interval: float = SCRATCHPAD_TIDY_INTERVAL_SECONDS,
        sla_hours: float = ledger_heartbeat.DEFAULT_SLA_HOURS,
        max_active_scratchpad: int = trust_graduation.DEFAULT_SCRATCHPAD_MAX_ACTIVE,
        stale_days: int = trust_graduation.DEFAULT_SCRATCHPAD_STALE_DAYS,
        sweep_timeout: float = DEFAULT_SWEEP_TIMEOUT_SECONDS,
        legacy_scratchpad_tidy: bool = False,
    ) -> None:
        if heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be positive")
        if tidy_interval <= 0:
            raise ValueError("tidy_interval must be positive")
        if sweep_timeout <= 0:
            raise ValueError("sweep_timeout must be positive")
        self.heartbeat_interval = float(heartbeat_interval)
        self.tidy_interval = float(tidy_interval)
        self.sla_hours = float(sla_hours)
        self.max_active_scratchpad = int(max_active_scratchpad)
        self.stale_days = int(stale_days)
        self.sweep_timeout = float(sweep_timeout)
        self.legacy_scratchpad_tidy = bool(legacy_scratchpad_tidy)
        self._last_heartbeat_mono: float | None = None
        self._last_tidy_mono: float | None = None
        self._heartbeat_fingerprints: dict[str, frozenset[str]] = {}

    async def run_if_due(
        self,
        mono_now: float | None = None,
        *,
        utc_now: datetime | None = None,
        pool=None,
    ) -> dict[str, Any]:
        """Run heartbeat patrol and/or scratchpad tidy when their intervals elapse."""
        now_mono = time.monotonic() if mono_now is None else float(mono_now)
        result: dict[str, Any] = {"heartbeat": None, "scratchpad_tidy": None}

        if (
            self._last_heartbeat_mono is None
            or (now_mono - self._last_heartbeat_mono) >= self.heartbeat_interval
        ):
            self._last_heartbeat_mono = now_mono
            try:
                async with asyncio.timeout(self.sweep_timeout):
                    sweep_kwargs: dict[str, Any] = {
                        "now": utc_now,
                        "sla_hours": self.sla_hours,
                        "pool": pool,
                    }
                    if "seen_fingerprints" in inspect.signature(run_heartbeat_sweep).parameters:
                        sweep_kwargs["seen_fingerprints"] = self._heartbeat_fingerprints
                    result["heartbeat"] = await run_heartbeat_sweep(**sweep_kwargs)
            except asyncio.CancelledError:
                raise
            except _POOL_UNAVAILABLE:
                logger.debug("digital employee heartbeat skipped: database pool unavailable")
            except Exception:
                logger.warning(
                    "digital employee heartbeat sweep failed; retrying on next interval",
                    exc_info=True,
                )

        if self.legacy_scratchpad_tidy and (
            self._last_tidy_mono is None
            or (now_mono - self._last_tidy_mono) >= self.tidy_interval
        ):
            self._last_tidy_mono = now_mono
            try:
                async with asyncio.timeout(self.sweep_timeout):
                    result["scratchpad_tidy"] = await run_scratchpad_tidy_sweep(
                        now=utc_now,
                        max_active=self.max_active_scratchpad,
                        stale_days=self.stale_days,
                        pool=pool,
                    )
            except asyncio.CancelledError:
                raise
            except _POOL_UNAVAILABLE:
                logger.debug("digital employee scratchpad tidy skipped: database pool unavailable")
            except Exception:
                logger.warning(
                    "digital employee scratchpad tidy sweep failed; retrying on next interval",
                    exc_info=True,
                )

        return result
