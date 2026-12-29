"""Quiet ``HEARTBEAT_OK`` Work-Ledger Patrol for Digital Employees (DE-4).

Scans open, blocked, and ``waiting_external`` Work Ledger items across Digital
Employees against explicit ``due_at`` deadlines or an SLA age threshold:

- When zero items are overdue, returns ``outcome="HEARTBEAT_OK"``,
  ``notify=False``, and ``escalated=[]`` so operators receive zero alert noise.
- When one or more items breach their deadline or SLA, returns
  ``outcome="ESCALATED"``, ``notify=True``, and a deterministic severity/age
  sorted list of escalated items.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from ..db import employee_collab_and_connectors as db_collab
from ..db import ledger as db_ledger

DEFAULT_SLA_HOURS = 24.0

ACTIVE_PATROL_STATUSES: frozenset[str] = frozenset({
    "open",
    "blocked",
    "waiting_external",
    "pending",
    "in_progress",
})

# Task-sourced ledger items whose underlying task is already ended or never
# started still surface as ``status="open"`` in the Work Ledger so operators
# can review or restart them, but they are not active SLA-patrolled runs.
INACTIVE_TASK_SOURCE_STATES: frozenset[str] = frozenset({
    "failed",
    "stopped",
    "completed",
    "cancelled",
    "init",
    "draft",
})

_SEVERITY_RANK: Mapping[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}


class HeartbeatOutcome(str, Enum):
    HEARTBEAT_OK = "HEARTBEAT_OK"
    ESCALATED = "ESCALATED"


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _resolve_manager_id(entry: Mapping[str, Any]) -> str | None:
    direct = entry.get("manager_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    owner = entry.get("owner")
    if isinstance(owner, str) and owner.startswith("manager:"):
        ref = owner.split(":", 1)[1].strip()
        return ref or None
    if entry.get("owner_kind") == "manager":
        ref = str(entry.get("owner_ref") or "").strip()
        return ref or None
    return None


def _resolve_severity(
    entry: Mapping[str, Any],
    *,
    status: str,
    overdue_hours: float,
    sla_hours: float,
) -> str:
    explicit = str(entry.get("severity") or entry.get("priority") or "").strip().lower()
    if explicit in _SEVERITY_RANK:
        return explicit
    if status == "blocked" and (overdue_hours >= sla_hours or overdue_hours >= 48.0):
        return "critical"
    if status == "blocked" or overdue_hours >= 24.0:
        return "high"
    if status == "waiting_external" or overdue_hours >= 6.0:
        return "medium"
    return "low"


@dataclass(frozen=True)
class EscalatedLedgerItem:
    """Single overdue or SLA-breached Work Ledger entry."""

    item_id: str
    manager_id: str | None
    title: str
    status: str
    severity: str
    breach_reason: str
    age_hours: float
    overdue_hours: float
    due_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "manager_id": self.manager_id,
            "title": self.title,
            "status": self.status,
            "severity": self.severity,
            "breach_reason": self.breach_reason,
            "age_hours": self.age_hours,
            "overdue_hours": self.overdue_hours,
            "due_at": self.due_at,
        }


@dataclass(frozen=True)
class LedgerHeartbeatResult:
    """Outcome of a Work-Ledger patrol evaluation."""

    outcome: HeartbeatOutcome
    notify: bool
    checked_at: str
    scanned_count: int
    due_count: int
    escalated_count: int
    sla_hours: float
    escalated: tuple[EscalatedLedgerItem, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "notify": self.notify,
            "checked_at": self.checked_at,
            "scanned_count": self.scanned_count,
            "due_count": self.due_count,
            "escalated_count": self.escalated_count,
            "sla_hours": self.sla_hours,
            "escalated": [item.to_dict() for item in self.escalated],
        }


def evaluate_ledger_heartbeat(
    entries: Iterable[Mapping[str, Any]],
    *,
    now: datetime | str | None = None,
    sla_hours: float = DEFAULT_SLA_HOURS,
) -> LedgerHeartbeatResult:
    """Pure evaluator scanning open/blocked/waiting_external Work Ledger items.

    - Returns ``outcome=HeartbeatOutcome.HEARTBEAT_OK``, ``notify=False``,
      ``escalated=()`` when zero items are overdue or SLA-breached.
    - Returns ``outcome=HeartbeatOutcome.ESCALATED``, ``notify=True``, and
      escalated items sorted by severity (critical -> low) then descending age.
    """
    if isinstance(sla_hours, bool) or float(sla_hours) <= 0:
        raise ValueError("sla_hours must be a positive number")
    sla = float(sla_hours)

    if now is None:
        current = datetime.now(timezone.utc)
    else:
        parsed_now = _parse_timestamp(now)
        if parsed_now is None:
            raise ValueError(f"invalid now timestamp: {now!r}")
        current = parsed_now

    scanned_count = 0
    escalated_items: list[EscalatedLedgerItem] = []

    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        status = str(raw.get("status") or "").strip().lower()
        if status not in ACTIVE_PATROL_STATUSES:
            continue
        source = raw.get("source")
        if isinstance(source, Mapping) and str(source.get("kind") or "").strip().lower() == "task":
            source_state = str(source.get("state") or "").strip().lower()
            if source_state in INACTIVE_TASK_SOURCE_STATES:
                continue
        scanned_count += 1

        item_id = str(raw.get("item_id") or raw.get("id") or "").strip() or f"item-{scanned_count}"
        title = str(raw.get("title") or "").strip() or item_id
        manager_id = _resolve_manager_id(raw)

        item_sla_raw = raw.get("sla_hours")
        item_sla = float(item_sla_raw) if (
            item_sla_raw is not None and not isinstance(item_sla_raw, bool) and float(item_sla_raw) > 0
        ) else sla

        due_dt = _parse_timestamp(raw.get("due_at"))
        updated_dt = _parse_timestamp(raw.get("updated_at"))
        created_dt = _parse_timestamp(raw.get("created_at"))
        ref_dt = updated_dt or created_dt

        age_hours = max(0.0, (current - ref_dt).total_seconds() / 3600.0) if ref_dt is not None else 0.0

        breached = False
        breach_reason = ""
        overdue_hours = 0.0

        if due_dt is not None:
            if due_dt < current:
                breached = True
                breach_reason = "past_due_at"
                overdue_hours = (current - due_dt).total_seconds() / 3600.0
        elif ref_dt is not None:
            if age_hours >= item_sla:
                breached = True
                breach_reason = "sla_breached"
                overdue_hours = max(0.0, age_hours - item_sla)

        if not breached:
            continue

        severity = _resolve_severity(
            raw,
            status=status,
            overdue_hours=overdue_hours,
            sla_hours=item_sla,
        )
        escalated_items.append(
            EscalatedLedgerItem(
                item_id=item_id,
                manager_id=manager_id,
                title=title,
                status=status,
                severity=severity,
                breach_reason=breach_reason,
                age_hours=round(age_hours, 2),
                overdue_hours=round(overdue_hours, 2),
                due_at=due_dt.isoformat() if due_dt is not None else None,
            )
        )

    escalated_items.sort(
        key=lambda item: (
            -_SEVERITY_RANK.get(item.severity, 0),
            -item.age_hours,
            -item.overdue_hours,
            item.item_id,
        )
    )

    due_count = len(escalated_items)
    if due_count == 0:
        return LedgerHeartbeatResult(
            outcome=HeartbeatOutcome.HEARTBEAT_OK,
            notify=False,
            checked_at=current.isoformat(),
            scanned_count=scanned_count,
            due_count=0,
            escalated_count=0,
            sla_hours=sla,
            escalated=(),
        )

    return LedgerHeartbeatResult(
        outcome=HeartbeatOutcome.ESCALATED,
        notify=True,
        checked_at=current.isoformat(),
        scanned_count=scanned_count,
        due_count=due_count,
        escalated_count=due_count,
        sla_hours=sla,
        escalated=tuple(escalated_items),
    )


async def run_ledger_heartbeat(
    *,
    manager_id: str | None = None,
    entries: Iterable[Mapping[str, Any]] | None = None,
    sla_hours: float = DEFAULT_SLA_HOURS,
    now: datetime | str | None = None,
    persist: bool = True,
    pool=None,
) -> dict[str, Any]:
    """Run Work-Ledger patrol across Digital Employees and persist the audit run."""
    cleaned_mgr = manager_id.strip() if isinstance(manager_id, str) and manager_id.strip() else None
    if entries is None:
        owner_filter = f"manager:{cleaned_mgr}" if cleaned_mgr else None
        ledger_items, _ = await db_ledger.list_items(
            status="open",
            owner=owner_filter,
            limit=db_ledger.LIST_MAX,
            db=pool,
        )
        source_entries: Iterable[Mapping[str, Any]] = ledger_items
    else:
        source_entries = list(entries)

    result = evaluate_ledger_heartbeat(source_entries, now=now, sla_hours=sla_hours)
    checked_dt = _parse_timestamp(result.checked_at)

    run_record: dict[str, Any] | None = None
    if persist:
        run_record = await db_collab.record_ledger_heartbeat_run(
            manager_id=cleaned_mgr,
            checked_at=checked_dt,
            due_count=result.due_count,
            escalated_count=result.escalated_count,
            outcome=result.outcome.value,
            details={
                "scanned_count": result.scanned_count,
                "sla_hours": result.sla_hours,
                "notify": result.notify,
                "escalated": [item.to_dict() for item in result.escalated],
            },
            pool=pool,
        )

    return {
        "run_id": run_record["run_id"] if run_record is not None else None,
        "manager_id": cleaned_mgr,
        **result.to_dict(),
    }
