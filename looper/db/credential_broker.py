"""Database persistence for Host Credential Broker leases, audit events, and settings."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from . import system_settings as db_system_settings
from .connection import get_pool

ENABLED_KEY = "credential_broker.enabled"
DEFAULT_TTL_KEY = "credential_broker.default_ttl_seconds"
LISTEN_MODE_KEY = "credential_broker.listen_mode"

DEFAULT_ENABLED = False
DEFAULT_TTL_SECONDS = 3600
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 3600
DEFAULT_LISTEN_MODE = "both"
VALID_LISTEN_MODES = frozenset({"both", "uds", "loopback"})
VALID_AUDIENCES = frozenset({"local", "sandbox", "remote_tunnel"})
VALID_STATES = frozenset({"active", "revoked", "expired"})
VALID_AUDIT_EVENT_KINDS = frozenset({
    "issued",
    "renewed",
    "revoked",
    "oauth_refreshed",
    "account_rotated",
    "rejected_invalid_token",
    "rejected_expired",
    "rejected_scope_violation",
    "rejected_ssrf_blocked",
})


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _new_lease_id() -> str:
    return f"cbl_{secrets.token_hex(6)}"


def _new_event_id() -> str:
    return f"cba_{secrets.token_hex(6)}"


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_ttl(raw: str | None, default: int = DEFAULT_TTL_SECONDS) -> int:
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, value))


def _row_to_lease(row: asyncpg.Record) -> dict[str, Any]:
    return {
        "lease_id": row["lease_id"],
        "token_sha256": row["token_sha256"],
        "run_id": row["run_id"],
        "session_key": row["session_key"],
        "provider_id": row["provider_id"],
        "account_id": row["account_id"],
        "runtime_type": row["runtime_type"],
        "audience": row["audience"],
        "host_id": row["host_id"],
        "allowed_upstream_host": row["allowed_upstream_host"],
        "state": row["state"],
        "request_count": int(row["request_count"]),
        "issued_at": _iso(row["issued_at"]),
        "last_used_at": _iso(row["last_used_at"]),
        "expires_at": _iso(row["expires_at"]),
        "revoked_at": _iso(row["revoked_at"]),
        "revoke_reason": row["revoke_reason"],
    }


def _row_to_audit(row: asyncpg.Record) -> dict[str, Any]:
    raw_detail = row["detail_json"]
    if isinstance(raw_detail, str):
        try:
            detail = json.loads(raw_detail)
        except json.JSONDecodeError:
            detail = {}
    elif isinstance(raw_detail, dict):
        detail = raw_detail
    else:
        detail = {}
    return {
        "event_id": row["event_id"],
        "lease_id": row["lease_id"],
        "run_id": row["run_id"],
        "provider_id": row["provider_id"],
        "event_kind": row["event_kind"],
        "detail": detail,
        "created_at": _iso(row["created_at"]),
    }


async def get_config(*, pool: asyncpg.Pool | None = None) -> dict[str, Any]:
    """Read Credential Broker settings from ``system_settings`` with safe default-off fallback."""
    rows = await db_system_settings.get_settings(
        (ENABLED_KEY, DEFAULT_TTL_KEY, LISTEN_MODE_KEY),
        pool=pool,
    )
    listen_mode = (rows.get(LISTEN_MODE_KEY) or DEFAULT_LISTEN_MODE).strip().lower()
    if listen_mode not in VALID_LISTEN_MODES:
        listen_mode = DEFAULT_LISTEN_MODE
    return {
        "enabled": _parse_bool(rows.get(ENABLED_KEY), DEFAULT_ENABLED),
        "default_ttl_seconds": _parse_ttl(rows.get(DEFAULT_TTL_KEY), DEFAULT_TTL_SECONDS),
        "listen_mode": listen_mode,
    }


async def update_config(
    *,
    enabled: bool | None = None,
    default_ttl_seconds: int | None = None,
    listen_mode: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Validate and persist Credential Broker configuration in ``system_settings``."""
    updates: dict[str, str | None] = {}
    if enabled is not None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        updates[ENABLED_KEY] = "true" if enabled else "false"
    if default_ttl_seconds is not None:
        if isinstance(default_ttl_seconds, bool) or not isinstance(default_ttl_seconds, int):
            raise ValueError("default_ttl_seconds must be an integer")
        if not (MIN_TTL_SECONDS <= default_ttl_seconds <= MAX_TTL_SECONDS):
            raise ValueError(
                f"default_ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}"
            )
        updates[DEFAULT_TTL_KEY] = str(default_ttl_seconds)
    if listen_mode is not None:
        mode = str(listen_mode).strip().lower()
        if mode not in VALID_LISTEN_MODES:
            raise ValueError(
                f"listen_mode must be one of {sorted(VALID_LISTEN_MODES)}; got {listen_mode!r}"
            )
        updates[LISTEN_MODE_KEY] = mode
    if updates:
        await db_system_settings.put_settings(updates, pool=pool)
    return await get_config(pool=pool)


async def create_lease(
    *,
    token_sha256: str,
    run_id: str,
    session_key: str = "",
    provider_id: str,
    runtime_type: str,
    allowed_upstream_host: str,
    expires_at: datetime,
    account_id: str | None = None,
    audience: str = "local",
    host_id: str | None = None,
    issued_at: datetime | None = None,
    lease_id: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Insert a new active broker lease (storing only ``token_sha256``, never plaintext)."""
    if len(token_sha256) != 64:
        raise ValueError("token_sha256 must be a 64-char hex digest")
    if audience not in VALID_AUDIENCES:
        raise ValueError(f"invalid audience: {audience!r}")
    now = issued_at or datetime.now(timezone.utc)
    if expires_at <= now:
        raise ValueError("expires_at must be strictly after issued_at")
    lid = lease_id or _new_lease_id()
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO credential_broker_leases (
            lease_id, token_sha256, run_id, session_key, provider_id,
            account_id, runtime_type, audience, host_id, allowed_upstream_host,
            state, request_count, issued_at, expires_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'active', 0, $11, $12)
        RETURNING *
        """,
        lid,
        token_sha256,
        run_id.strip(),
        session_key,
        provider_id.strip(),
        account_id,
        runtime_type.strip(),
        audience,
        host_id,
        allowed_upstream_host.strip().lower(),
        now,
        expires_at,
    )
    assert row is not None
    return _row_to_lease(row)


async def get_lease_by_id(
    lease_id: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT * FROM credential_broker_leases WHERE lease_id = $1",
        lease_id,
    )
    return _row_to_lease(row) if row is not None else None


async def get_lease_by_token_sha256(
    token_sha256: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT * FROM credential_broker_leases WHERE token_sha256 = $1",
        token_sha256,
    )
    return _row_to_lease(row) if row is not None else None


async def list_leases(
    *,
    state: str | None = None,
    run_id: str | None = None,
    provider_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """List leases ordered by newest first, bounded by ``limit`` (1..500)."""
    pool = pool or get_pool()
    bounded_limit = max(1, min(500, int(limit)))
    bounded_offset = max(0, int(offset))
    clauses: list[str] = []
    params: list[Any] = []
    if state is not None:
        if state not in VALID_STATES:
            raise ValueError(f"invalid lease state: {state!r}")
        params.append(state)
        clauses.append(f"state = ${len(params)}")
    if run_id is not None and run_id.strip():
        params.append(run_id.strip())
        clauses.append(f"run_id = ${len(params)}")
    if provider_id is not None and provider_id.strip():
        params.append(provider_id.strip())
        clauses.append(f"provider_id = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend([bounded_limit, bounded_offset])
    rows = await pool.fetch(
        f"""
        SELECT * FROM credential_broker_leases
        {where}
        ORDER BY issued_at DESC, lease_id DESC
        LIMIT ${len(params) - 1} OFFSET ${len(params)}
        """,
        *params,
    )
    return [_row_to_lease(row) for row in rows]


async def renew_lease(
    lease_id: str,
    *,
    expires_at: datetime,
    now: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Extend ``expires_at`` on an active lease."""
    pool = pool or get_pool()
    current = now or datetime.now(timezone.utc)
    row = await pool.fetchrow(
        """
        UPDATE credential_broker_leases
        SET expires_at = GREATEST(expires_at, $2)
        WHERE lease_id = $1 AND state = 'active' AND expires_at > $3
        RETURNING *
        """,
        lease_id,
        expires_at,
        current,
    )
    return _row_to_lease(row) if row is not None else None


async def renew_run_leases(
    run_id: str,
    *,
    extend_seconds: int = DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Renew all active non-expired leases belonging to ``run_id``."""
    pool = pool or get_pool()
    current = now or datetime.now(timezone.utc)
    new_expiry = current + timedelta(seconds=max(MIN_TTL_SECONDS, min(MAX_TTL_SECONDS, extend_seconds)))
    rows = await pool.fetch(
        """
        UPDATE credential_broker_leases
        SET expires_at = GREATEST(expires_at, $2)
        WHERE run_id = $1 AND state = 'active' AND expires_at > $3
        RETURNING *
        """,
        run_id.strip(),
        new_expiry,
        current,
    )
    return [_row_to_lease(row) for row in rows]


async def revoke_lease(
    lease_id: str,
    *,
    reason: str = "",
    revoked_at: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Immediately transition a lease to ``revoked``."""
    pool = pool or get_pool()
    ts = revoked_at or datetime.now(timezone.utc)
    row = await pool.fetchrow(
        """
        UPDATE credential_broker_leases
        SET state = 'revoked',
            revoked_at = COALESCE(revoked_at, $2),
            revoke_reason = CASE WHEN $3 <> '' THEN $3 ELSE revoke_reason END
        WHERE lease_id = $1 AND state <> 'revoked'
        RETURNING *
        """,
        lease_id,
        ts,
        reason[:256],
    )
    if row is None:
        return await get_lease_by_id(lease_id, pool=pool)
    return _row_to_lease(row)


async def revoke_run_leases(
    run_id: str,
    *,
    reason: str = "",
    revoked_at: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Immediately revoke all non-revoked leases for ``run_id``."""
    pool = pool or get_pool()
    ts = revoked_at or datetime.now(timezone.utc)
    rows = await pool.fetch(
        """
        UPDATE credential_broker_leases
        SET state = 'revoked',
            revoked_at = COALESCE(revoked_at, $2),
            revoke_reason = CASE WHEN $3 <> '' THEN $3 ELSE revoke_reason END
        WHERE run_id = $1 AND state <> 'revoked'
        RETURNING *
        """,
        run_id.strip(),
        ts,
        reason[:256],
    )
    return [_row_to_lease(row) for row in rows]


async def mark_expired_leases(
    *,
    now: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> int:
    """Transition active leases past ``expires_at`` to ``expired``."""
    pool = pool or get_pool()
    current = now or datetime.now(timezone.utc)
    rows = await pool.fetch(
        """
        UPDATE credential_broker_leases
        SET state = 'expired'
        WHERE state = 'active' AND expires_at <= $1
        RETURNING lease_id
        """,
        current,
    )
    return len(rows)


async def record_lease_usage(
    lease_id: str,
    *,
    count_delta: int = 1,
    used_at: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> None:
    """Increment request_count and update last_used_at."""
    pool = pool or get_pool()
    ts = used_at or datetime.now(timezone.utc)
    await pool.execute(
        """
        UPDATE credential_broker_leases
        SET request_count = request_count + $2,
            last_used_at = $3
        WHERE lease_id = $1
        """,
        lease_id,
        max(1, int(count_delta)),
        ts,
    )


async def count_active_leases(*, pool: asyncpg.Pool | None = None) -> int:
    pool = pool or get_pool()
    count = await pool.fetchval(
        "SELECT COUNT(*) FROM credential_broker_leases WHERE state = 'active' AND expires_at > now()"
    )
    return int(count or 0)


async def record_audit_event(
    *,
    event_kind: str,
    lease_id: str | None = None,
    run_id: str = "",
    provider_id: str = "",
    detail: dict[str, Any] | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Append a structured audit event (caller must ensure ``detail`` contains no raw secrets)."""
    if event_kind not in VALID_AUDIT_EVENT_KINDS:
        raise ValueError(f"invalid audit event_kind: {event_kind!r}")
    pool = pool or get_pool()
    eid = _new_event_id()
    payload = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
    row = await pool.fetchrow(
        """
        INSERT INTO credential_broker_audit_events (
            event_id, lease_id, run_id, provider_id, event_kind, detail_json
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
        RETURNING *
        """,
        eid,
        lease_id,
        run_id,
        provider_id,
        event_kind,
        payload,
    )
    assert row is not None
    return _row_to_audit(row)


async def list_audit_events(
    *,
    event_kind: str | None = None,
    lease_id: str | None = None,
    run_id: str | None = None,
    limit: int = 100,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    bounded_limit = max(1, min(500, int(limit)))
    clauses: list[str] = []
    params: list[Any] = []
    if event_kind is not None:
        if event_kind not in VALID_AUDIT_EVENT_KINDS:
            raise ValueError(f"invalid audit event_kind: {event_kind!r}")
        params.append(event_kind)
        clauses.append(f"event_kind = ${len(params)}")
    if lease_id is not None:
        params.append(lease_id)
        clauses.append(f"lease_id = ${len(params)}")
    if run_id is not None:
        params.append(run_id)
        clauses.append(f"run_id = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(bounded_limit)
    rows = await pool.fetch(
        f"""
        SELECT * FROM credential_broker_audit_events
        {where}
        ORDER BY created_at DESC, event_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_row_to_audit(row) for row in rows]


async def summarize_recent_audit_events(
    *,
    hours: int = 24,
    pool: asyncpg.Pool | None = None,
) -> dict[str, int]:
    """Return counts grouped by ``event_kind`` over the last ``hours`` hours."""
    pool = pool or get_pool()
    since = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
    rows = await pool.fetch(
        """
        SELECT event_kind, COUNT(*) AS cnt
        FROM credential_broker_audit_events
        WHERE created_at >= $1
        GROUP BY event_kind
        """,
        since,
    )
    return {row["event_kind"]: int(row["cnt"]) for row in rows}
