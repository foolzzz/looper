"""Database repository for the built-in System Incidents Ledger.

Pure DB layer (never imports ``looper.agents``). Persists deduplicated active
incidents and resolved history in ``system_incidents``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from typing import Any

from .connection import get_pool

VALID_SEVERITIES = frozenset({"info", "warn", "error", "critical"})
VALID_STATES = frozenset({"open", "acknowledged", "resolved"})
VALID_STATE_FILTERS = VALID_STATES | frozenset({"active"})

MAX_LIST_LIMIT = 200
DEFAULT_LIST_LIMIT = 100

_INCIDENT_COLUMNS = (
    "incident_id, dedup_key, source, component, severity, state, "
    "summary, detail_json, remediation, occurrences, "
    "first_seen_at, last_seen_at, acknowledged_at, acknowledged_by, "
    "resolved_at, resolution_note"
)


class IncidentStateError(ValueError):
    """Raised when an incident state transition is not permitted."""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _normalize_detail_json(detail: Any) -> str:
    if detail is None:
        return "{}"
    if isinstance(detail, str):
        stripped = detail.strip()
        return stripped if stripped else "{}"
    return json.dumps(detail, ensure_ascii=False, sort_keys=True)


def _incident_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return dict(row)


def _new_incident_id() -> str:
    return f"inc-{uuid.uuid4().hex[:12]}"


async def record_or_bump_incident(
    *,
    dedup_key: str,
    source: str,
    component: str,
    severity: str,
    summary: str,
    detail_json: Any = "{}",
    remediation: str = "",
    incident_id: str | None = None,
    now: datetime | None = None,
    bump_unchanged: bool = True,
    pool=None,
) -> dict[str, Any]:
    """Idempotently open a new incident or bump the active one for ``dedup_key``.

    When ``bump_unchanged`` is False, a conflict whose ``(source, component,
    severity, summary, detail_json, remediation)`` matches the active row leaves
    the database untouched and returns the existing active row.
    """
    dedup = dedup_key.strip()
    src = source.strip()
    comp = component.strip()
    sev = severity.strip().lower()
    text_summary = summary.strip()
    if not dedup:
        raise ValueError("dedup_key must not be empty")
    if not src:
        raise ValueError("source must not be empty")
    if not comp:
        raise ValueError("component must not be empty")
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"unsupported severity: {severity!r}")
    if not text_summary:
        raise ValueError("summary must not be empty")

    ts = _utc_now(now)
    row_id = (incident_id or "").strip() or _new_incident_id()
    encoded_detail = _normalize_detail_json(detail_json)
    remediation_text = (remediation or "").strip()
    bounded_dedup = dedup[:300]

    distinct_where = (
        ""
        if bump_unchanged
        else """
        WHERE (
            system_incidents.source,
            system_incidents.component,
            system_incidents.severity,
            system_incidents.summary,
            system_incidents.detail_json,
            system_incidents.remediation
        ) IS DISTINCT FROM (
            EXCLUDED.source,
            EXCLUDED.component,
            EXCLUDED.severity,
            EXCLUDED.summary,
            EXCLUDED.detail_json,
            EXCLUDED.remediation
        )"""
    )

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO system_incidents (
            incident_id, dedup_key, source, component, severity, state,
            summary, detail_json, remediation, occurrences,
            first_seen_at, last_seen_at
        )
        VALUES ($1, $2, $3, $4, $5, 'open', $6, $7, $8, 1, $9, $9)
        ON CONFLICT (dedup_key) WHERE state <> 'resolved'
        DO UPDATE SET
            source = EXCLUDED.source,
            component = EXCLUDED.component,
            severity = EXCLUDED.severity,
            summary = EXCLUDED.summary,
            detail_json = EXCLUDED.detail_json,
            remediation = EXCLUDED.remediation,
            occurrences = system_incidents.occurrences + 1,
            last_seen_at = EXCLUDED.last_seen_at{distinct_where}
        RETURNING {_INCIDENT_COLUMNS}
        """,
        row_id,
        bounded_dedup,
        src[:120],
        comp[:200],
        sev,
        text_summary[:500],
        encoded_detail[:16_000],
        remediation_text[:2000],
        ts,
    )
    if row is None:
        row = await pool.fetchrow(
            f"""
            SELECT {_INCIDENT_COLUMNS}
            FROM system_incidents
            WHERE dedup_key = $1 AND state <> 'resolved'
            LIMIT 1
            """,
            bounded_dedup,
        )
    return _incident_dict(row)


async def auto_resolve_missing_incidents(
    source: str,
    active_dedup_keys: Collection[str],
    resolution_note: str = "Check returned healthy",
    *,
    protected_components: Collection[str] = (),
    now: datetime | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    """Mark active incidents for ``source`` whose ``dedup_key`` is no longer failing as resolved."""
    src = source.strip()
    if not src:
        raise ValueError("source must not be empty")
    ts = _utc_now(now)
    active_keys = sorted({k.strip() for k in active_dedup_keys if isinstance(k, str) and k.strip()})
    protected = sorted({c.strip() for c in protected_components if isinstance(c, str) and c.strip()})
    note = (resolution_note or "").strip()[:1000]

    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        UPDATE system_incidents
        SET state = 'resolved',
            resolved_at = $3,
            resolution_note = $4
        WHERE source = $1
          AND state <> 'resolved'
          AND NOT (dedup_key = ANY($2::text[]))
          AND NOT (component = ANY($5::text[]))
        RETURNING {_INCIDENT_COLUMNS}
        """,
        src,
        active_keys,
        ts,
        note,
        protected,
    )
    return [_incident_dict(row) for row in rows]


async def get_incident(incident_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_INCIDENT_COLUMNS} FROM system_incidents WHERE incident_id = $1",
        incident_id.strip(),
    )
    return _incident_dict(row) if row is not None else None


async def list_incidents(
    state: str | None = None,
    component: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    *,
    pool=None,
) -> list[dict[str, Any]]:
    """List incidents ordered active-first (open -> acknowledged -> resolved), then ``last_seen_at DESC``."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    bounded = max(1, min(limit, MAX_LIST_LIMIT))

    clauses: list[str] = []
    params: list[Any] = []

    if state is not None and state.strip():
        state_val = state.strip().lower()
        if state_val not in VALID_STATE_FILTERS:
            raise ValueError(f"unsupported incident state: {state!r}")
        if state_val == "active":
            clauses.append("state IN ('open', 'acknowledged')")
        else:
            params.append(state_val)
            clauses.append(f"state = ${len(params)}")

    if component is not None and component.strip():
        params.append(component.strip())
        clauses.append(f"component = ${len(params)}")

    params.append(bounded)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        SELECT {_INCIDENT_COLUMNS}
        FROM system_incidents
        {where_sql}
        ORDER BY
            CASE state
                WHEN 'open' THEN 0
                WHEN 'acknowledged' THEN 1
                ELSE 2
            END ASC,
            last_seen_at DESC,
            incident_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_incident_dict(row) for row in rows]


async def summarize_incidents(*, pool=None) -> dict[str, Any]:
    """Return counts by state plus the latest open/active incident summary."""
    pool = pool or get_pool()
    counts_rows = await pool.fetch(
        """
        SELECT state, COUNT(*)::int AS cnt
        FROM system_incidents
        GROUP BY state
        """
    )
    counts = {"open": 0, "acknowledged": 0, "resolved": 0}
    for row in counts_rows:
        st = row["state"]
        if st in counts:
            counts[st] = int(row["cnt"])

    latest_row = await pool.fetchrow(
        f"""
        SELECT {_INCIDENT_COLUMNS}
        FROM system_incidents
        WHERE state <> 'resolved'
        ORDER BY
            CASE state WHEN 'open' THEN 0 ELSE 1 END ASC,
            last_seen_at DESC,
            incident_id DESC
        LIMIT 1
        """
    )
    return {
        "open": counts["open"],
        "acknowledged": counts["acknowledged"],
        "resolved": counts["resolved"],
        "active": counts["open"] + counts["acknowledged"],
        "latest_active": _incident_dict(latest_row) if latest_row is not None else None,
    }


async def acknowledge_incident(
    incident_id: str,
    actor: str | None = None,
    *,
    now: datetime | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Transition an open incident to ``acknowledged`` (idempotent if already acknowledged)."""
    inc_id = incident_id.strip()
    if not inc_id:
        raise ValueError("incident_id must not be empty")
    ts = _utc_now(now)
    actor_name = (actor or "").strip()[:120] or "operator"

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE system_incidents
        SET state = 'acknowledged',
            acknowledged_at = COALESCE(acknowledged_at, $2),
            acknowledged_by = COALESCE(NULLIF($3, ''), acknowledged_by, 'operator')
        WHERE incident_id = $1
          AND state <> 'resolved'
        RETURNING {_INCIDENT_COLUMNS}
        """,
        inc_id,
        ts,
        actor_name,
    )
    if row is not None:
        return _incident_dict(row)

    existing = await pool.fetchrow(
        "SELECT state FROM system_incidents WHERE incident_id = $1",
        inc_id,
    )
    if existing is None:
        return None
    if existing["state"] == "resolved":
        raise IncidentStateError(f"incident {inc_id} is already resolved")
    return None


async def resolve_incident(
    incident_id: str,
    note: str | None = None,
    *,
    now: datetime | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Mark an incident as ``resolved`` with an optional resolution note."""
    inc_id = incident_id.strip()
    if not inc_id:
        raise ValueError("incident_id must not be empty")
    ts = _utc_now(now)
    note_val = note.strip()[:1000] if isinstance(note, str) else None

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE system_incidents
        SET state = 'resolved',
            resolved_at = COALESCE(resolved_at, $2),
            resolution_note = CASE
                WHEN $3::text IS NOT NULL THEN $3::text
                ELSE COALESCE(resolution_note, '')
            END
        WHERE incident_id = $1
        RETURNING {_INCIDENT_COLUMNS}
        """,
        inc_id,
        ts,
        note_val,
    )
    return _incident_dict(row) if row is not None else None
