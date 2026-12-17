"""Async reconciler that projects live health/status checks into ``system_incidents``.

Converts failing or warning check items from ``/api/v1/system/status`` (and any
caller-supplied diagnostic checks) into stable ``dedup_key`` entries, opens or
bumps active incidents, and auto-resolves incidents whose checks return healthy.

All operations are strictly non-blocking and fault-tolerant: database outages,
read-only degraded mode, or timeouts never propagate to ``system.status``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from ..db import system_incidents as db_incidents
from ..db.connection import PoolFencedError, PoolNotInitializedError
from .log_redaction import redact_diagnostic

logger = logging.getLogger(__name__)

DEFAULT_SOURCE = "status_checks"
DEFAULT_RECONCILE_TIMEOUT_SECONDS = 2.0
_CRITICAL_COMPONENTS = frozenset({"database", "process_confinement"})
_UNUSED_PROFILE_ADVISORY_FRAGMENT = "no active role, manager, or task uses this profile"


def is_non_actionable_advisory_check(check: Mapping[str, Any]) -> bool:
    """Return ``True`` for advisory ``warn`` checks that should not open incidents.

    Unused saved profiles emit a ``warn`` status check explaining that no active
    role, manager, or task uses the profile, age-skipped or auto-retrying
    ``lark_catchup:*`` checks emit ``warn`` (while real catch-up failures emit
    ``fail``), or checks may explicitly set ``advisory: True``. Failures
    (``status == "fail"``) are never suppressed.
    """
    status = str(check.get("status") or "").strip().lower()
    if status != "warn":
        return False
    if check.get("advisory") is True:
        return True
    check_id = str(check.get("id") or "").strip()
    if check_id.startswith("lark_catchup:"):
        return True
    detail = str(check.get("detail") or "").lower()
    segments = [part.strip() for part in detail.split(";") if part.strip()]
    return bool(segments) and all(_UNUSED_PROFILE_ADVISORY_FRAGMENT in part for part in segments)


def _clean_token(value: str, fallback: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-:/") else "_" for ch in value.strip())
    return cleaned.strip("._-:/") or fallback


def parse_check_identity(check: Mapping[str, Any], *, source: str = DEFAULT_SOURCE) -> tuple[str, str, str]:
    """Derive ``(component, code_or_kind, dedup_key)`` from a status check mapping.

    Composite check IDs of the form ``<kind>:<component>`` (for example
    ``channel_down:channel-lark``) split into ``component`` and ``code_or_kind``;
    plain IDs use ``id`` as ``component`` and ``status`` as ``code_or_kind``.
    """
    raw_id = str(check.get("id") or "unknown").strip()
    raw_status = str(check.get("status") or "fail").strip().lower()
    if ":" in raw_id:
        kind_part, comp_part = raw_id.split(":", 1)
        component = _clean_token(comp_part, "unknown")
        code_or_kind = _clean_token(kind_part, raw_status or "fail")
    else:
        component = _clean_token(raw_id, "unknown")
        code_or_kind = _clean_token(raw_status, "fail")
    src = _clean_token(source, DEFAULT_SOURCE)
    dedup_key = f"{src}:{component}:{code_or_kind}"
    return component, code_or_kind, dedup_key


def map_check_severity(component: str, status: str) -> str | None:
    """Map check status to incident severity, or ``None`` if healthy/non-actionable."""
    normalized = status.strip().lower()
    if normalized == "fail":
        return "critical" if component in _CRITICAL_COMPONENTS else "error"
    if normalized == "warn":
        return "warn"
    return None


def build_incident_payload(
    check: Mapping[str, Any],
    *,
    source: str = DEFAULT_SOURCE,
) -> dict[str, Any] | None:
    """Convert a single status check dict into a normalized incident record payload.

    Returns ``None`` when the check is not failing/warning (``ok``, ``skip``, ``pending``)
    or when it is a non-actionable advisory warning.
    """
    if is_non_actionable_advisory_check(check):
        return None
    status = str(check.get("status") or "").strip().lower()
    component, code_or_kind, dedup_key = parse_check_identity(check, source=source)
    severity = map_check_severity(component, status)
    if severity is None:
        return None

    label = redact_diagnostic(str(check.get("label") or component).strip())
    detail = redact_diagnostic(str(check.get("detail") or "").strip())
    remediation = redact_diagnostic(str(check.get("fix") or "").strip())
    summary = f"{label}: {detail}" if detail else label
    detail_payload = {
        "check_id": str(check.get("id") or ""),
        "label": label,
        "status": status,
        "kind": code_or_kind,
        "detail": detail,
    }
    return {
        "dedup_key": dedup_key,
        "source": source,
        "component": component,
        "severity": severity,
        "summary": summary[:500],
        "detail_json": json.dumps(detail_payload, ensure_ascii=False, sort_keys=True),
        "remediation": remediation[:2000],
    }


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def serialize_incident(row: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a ``system_incidents`` DB row for the public ``/api/v1/incidents/*`` surface."""
    return {
        "incident_id": str(row["incident_id"]),
        "dedup_key": str(row["dedup_key"]),
        "source": str(row["source"]),
        "component": str(row["component"]),
        "severity": str(row["severity"]),
        "state": str(row["state"]),
        "summary": str(row["summary"]),
        "detail_json": str(row.get("detail_json") or "{}"),
        "remediation": str(row.get("remediation") or ""),
        "occurrences": int(row.get("occurrences") or 1),
        "first_seen_at": _iso(row.get("first_seen_at")) or "",
        "last_seen_at": _iso(row.get("last_seen_at")) or "",
        "acknowledged_at": _iso(row.get("acknowledged_at")),
        "acknowledged_by": row.get("acknowledged_by"),
        "resolved_at": _iso(row.get("resolved_at")),
        "resolution_note": row.get("resolution_note"),
    }


def serialize_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize ``db_incidents.summarize_incidents()`` output."""
    latest = summary.get("latest_active")
    return {
        "open": int(summary.get("open", 0)),
        "acknowledged": int(summary.get("acknowledged", 0)),
        "resolved": int(summary.get("resolved", 0)),
        "active": int(summary.get("active", 0)),
        "latest_active": serialize_incident(latest) if isinstance(latest, Mapping) else None,
    }


async def reconcile_status_checks(
    checks: Sequence[Mapping[str, Any]],
    *,
    source: str = DEFAULT_SOURCE,
    timeout_seconds: float = DEFAULT_RECONCILE_TIMEOUT_SECONDS,
    pool=None,
) -> dict[str, Any]:
    """Reconcile a snapshot of live health checks into ``system_incidents``.

    - Failing/warning checks open or bump active incidents keyed by ``dedup_key``.
    - Previously active incidents for ``source`` whose checks are no longer failing
      (and not ``pending``) are auto-resolved.
    - Non-blocking and fault-tolerant: never raises if the DB is unavailable,
      read-only, fenced, or times out.
    """
    payloads: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    pending_components: set[str] = set()

    for check in checks:
        if not isinstance(check, Mapping):
            continue
        status = str(check.get("status") or "").strip().lower()
        if status == "pending":
            comp, _, _ = parse_check_identity(check, source=source)
            pending_components.add(comp)
            continue
        payload = build_incident_payload(check, source=source)
        if payload is None:
            continue
        key = payload["dedup_key"]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        payloads.append(payload)

    try:
        async with asyncio.timeout(timeout_seconds):
            recorded = 0
            for item in payloads:
                await db_incidents.record_or_bump_incident(
                    dedup_key=item["dedup_key"],
                    source=item["source"],
                    component=item["component"],
                    severity=item["severity"],
                    summary=item["summary"],
                    detail_json=item["detail_json"],
                    remediation=item["remediation"],
                    bump_unchanged=False,
                    pool=pool,
                )
                recorded += 1

            resolved_rows = await db_incidents.auto_resolve_missing_incidents(
                source,
                seen_keys,
                resolution_note="Health check returned healthy",
                protected_components=pending_components,
                pool=pool,
            )
            return {"recorded": recorded, "resolved": len(resolved_rows), "skipped": False}
    except (PoolNotInitializedError, PoolFencedError):
        logger.debug("incident reconciliation skipped: database pool unavailable")
        return {"recorded": 0, "resolved": 0, "skipped": True}
    except asyncpg.ReadOnlySQLTransactionError:
        logger.debug("incident reconciliation skipped: database is read-only")
        return {"recorded": 0, "resolved": 0, "skipped": True}
    except TimeoutError:
        logger.warning("incident reconciliation timed out after %.2fs", timeout_seconds)
        return {"recorded": 0, "resolved": 0, "skipped": True}
    except Exception:
        logger.warning("incident reconciliation failed; ignoring to keep status responsive", exc_info=True)
        return {"recorded": 0, "resolved": 0, "skipped": True}
