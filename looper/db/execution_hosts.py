"""Database storage helpers for remote execution hosts, instance leases, and reap audit (migration 2920).

Pure DB layer (never imports ``looper.agents``). Manages:
- ``execution_hosts``: named local / SSH DevBox / container runner / recipe targets;
- ``workspace_env_instance_leases``: heartbeat leases and reap retry counters;
- ``workspace_env_reap_audit``: append-only audit log of every orphan/auto-cleanup attempt;
- ``remote_execution.enabled`` system setting (default-off ``false``).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping, Iterable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any

from . import system_settings as db_system_settings
from .connection import _connection, get_pool

REMOTE_EXECUTION_ENABLED_KEY = "remote_execution.enabled"
DEFAULT_REMOTE_EXECUTION_ENABLED = False

VALID_HOST_KINDS = frozenset({"local", "ssh_devbox", "container_runner", "recipe"})
VALID_DOCTOR_STATUSES = frozenset({"unknown", "pass", "warn", "fail"})
VALID_REAP_REASONS = frozenset({
    "task_finished",
    "setup_failed_auto_cleanup",
    "lease_expired_orphan",
    "operator_manual",
    "startup_reconcile",
})
VALID_REAP_OUTCOMES = frozenset({"destroyed", "failed", "already_gone"})

HOST_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
DEFAULT_MAX_CONCURRENT_RUNS = 4
MIN_MAX_CONCURRENT_RUNS = 1
MAX_MAX_CONCURRENT_RUNS = 64
DEFAULT_INSTANCE_LEASE_TTL_SECONDS = 3600
MAX_ERROR_CHARS = 1000

_HOST_COLUMNS = (
    "host_id, name, host_kind, ssh_host, remote_workdir, container_image, "
    "recipe_config_json, broker_tunnel_required, max_concurrent_runs, enabled, "
    "last_doctor_status, last_doctor_at, last_doctor_json, created_at, updated_at"
)

_LEASE_COLUMNS = (
    "instance_id, host_id, owner_run_id, broker_lease_id, heartbeat_at, "
    "lease_expires_at, auto_reap_on_failure, reap_attempts, last_reap_attempt_at, updated_at"
)

_AUDIT_COLUMNS = (
    "audit_id, instance_id, host_id, trigger_reason, outcome, duration_ms, error_summary, created_at"
)


def _new_host_id() -> str:
    return f"eh_{secrets.token_hex(6)}"


def _new_audit_id() -> str:
    return f"wra_{secrets.token_hex(6)}"


def _decode_json(value: Any, *, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def validate_host_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("host name must be a string")
    cleaned = name.strip()
    if not cleaned or not HOST_NAME_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "host name must be 1-64 characters of letters, digits, '.', '_', '-' starting with alphanumeric"
        )
    return cleaned


def _normalize_host_row(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_recipe = _decode_json(row.get("recipe_config_json"), fallback={})
    raw_doctor = _decode_json(row.get("last_doctor_json"), fallback={})
    return {
        "host_id": str(row["host_id"]),
        "name": str(row["name"]),
        "host_kind": str(row["host_kind"]),
        "ssh_host": str(row.get("ssh_host") or ""),
        "remote_workdir": str(row.get("remote_workdir") or ""),
        "container_image": str(row.get("container_image") or ""),
        "recipe_config_json": dict(raw_recipe) if isinstance(raw_recipe, Mapping) else {},
        "broker_tunnel_required": bool(row.get("broker_tunnel_required", True)),
        "max_concurrent_runs": int(row.get("max_concurrent_runs") or DEFAULT_MAX_CONCURRENT_RUNS),
        "enabled": bool(row.get("enabled", True)),
        "last_doctor_status": str(row.get("last_doctor_status") or "unknown"),
        "last_doctor_at": _iso(row.get("last_doctor_at")),
        "last_doctor_json": dict(raw_doctor) if isinstance(raw_doctor, Mapping) else {},
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _normalize_lease_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "instance_id": str(row["instance_id"]),
        "host_id": str(row["host_id"]) if row.get("host_id") is not None else None,
        "owner_run_id": str(row["owner_run_id"]) if row.get("owner_run_id") is not None else None,
        "broker_lease_id": str(row["broker_lease_id"]) if row.get("broker_lease_id") is not None else None,
        "heartbeat_at": _iso(row.get("heartbeat_at")),
        "lease_expires_at": _iso(row.get("lease_expires_at")),
        "auto_reap_on_failure": bool(row.get("auto_reap_on_failure", True)),
        "reap_attempts": int(row.get("reap_attempts") or 0),
        "last_reap_attempt_at": _iso(row.get("last_reap_attempt_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _normalize_audit_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "audit_id": str(row["audit_id"]),
        "instance_id": str(row["instance_id"]),
        "host_id": str(row["host_id"]) if row.get("host_id") is not None else None,
        "trigger_reason": str(row["trigger_reason"]),
        "outcome": str(row["outcome"]),
        "duration_ms": int(row.get("duration_ms") or 0),
        "error_summary": str(row.get("error_summary") or ""),
        "created_at": _iso(row.get("created_at")),
    }


# --- System setting (default-off guard) ---


async def is_remote_execution_enabled(*, pool=None) -> bool:
    rows = await db_system_settings.get_settings((REMOTE_EXECUTION_ENABLED_KEY,), pool=pool)
    return _parse_bool(rows.get(REMOTE_EXECUTION_ENABLED_KEY), DEFAULT_REMOTE_EXECUTION_ENABLED)


async def set_remote_execution_enabled(enabled: bool, *, pool=None) -> bool:
    val = "true" if bool(enabled) else "false"
    await db_system_settings.put_settings({REMOTE_EXECUTION_ENABLED_KEY: val}, pool=pool)
    return bool(enabled)


# --- Execution Hosts CRUD ---


async def list_hosts(
    *,
    enabled_only: bool = False,
    host_kind: str | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    if host_kind is not None and host_kind not in VALID_HOST_KINDS:
        raise ValueError(f"unsupported host_kind: {host_kind!r}")
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        SELECT {_HOST_COLUMNS}
        FROM execution_hosts
        WHERE ($1::boolean = false OR enabled = true)
          AND ($2::text IS NULL OR host_kind = $2)
        ORDER BY name ASC
        """,
        bool(enabled_only),
        host_kind,
    )
    return [_normalize_host_row(row) for row in rows]


async def get_host_by_id(host_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_HOST_COLUMNS} FROM execution_hosts WHERE host_id = $1",
        host_id,
    )
    return _normalize_host_row(row) if row is not None else None


async def get_host_by_name(name: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_HOST_COLUMNS} FROM execution_hosts WHERE name = $1",
        name,
    )
    return _normalize_host_row(row) if row is not None else None


async def get_host(host_id_or_name: str, *, pool=None) -> dict[str, Any] | None:
    cleaned = str(host_id_or_name or "").strip()
    if not cleaned:
        return None
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_HOST_COLUMNS} FROM execution_hosts WHERE host_id = $1 OR name = $1 LIMIT 1",
        cleaned,
    )
    return _normalize_host_row(row) if row is not None else None


async def upsert_host(
    *,
    name: str,
    host_kind: str,
    ssh_host: str = "",
    remote_workdir: str = "",
    container_image: str = "",
    recipe_config_json: Mapping[str, Any] | None = None,
    broker_tunnel_required: bool = True,
    max_concurrent_runs: int = DEFAULT_MAX_CONCURRENT_RUNS,
    enabled: bool = True,
    host_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    clean_name = validate_host_name(name)
    if host_kind not in VALID_HOST_KINDS:
        raise ValueError(f"unsupported host_kind: {host_kind!r}")
    runs = int(max_concurrent_runs)
    if not (MIN_MAX_CONCURRENT_RUNS <= runs <= MAX_MAX_CONCURRENT_RUNS):
        raise ValueError(
            f"max_concurrent_runs must be between {MIN_MAX_CONCURRENT_RUNS} and {MAX_MAX_CONCURRENT_RUNS}"
        )
    recipe_dict = dict(recipe_config_json) if isinstance(recipe_config_json, Mapping) else {}
    pool = pool or get_pool()

    existing = await get_host_by_name(clean_name, pool=pool)
    resolved_id = host_id or (existing["host_id"] if existing is not None else _new_host_id())

    row = await pool.fetchrow(
        f"""
        INSERT INTO execution_hosts (
            host_id, name, host_kind, ssh_host, remote_workdir, container_image,
            recipe_config_json, broker_tunnel_required, max_concurrent_runs, enabled,
            updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, now())
        ON CONFLICT (name) DO UPDATE SET
            host_kind = EXCLUDED.host_kind,
            ssh_host = EXCLUDED.ssh_host,
            remote_workdir = EXCLUDED.remote_workdir,
            container_image = EXCLUDED.container_image,
            recipe_config_json = EXCLUDED.recipe_config_json,
            broker_tunnel_required = EXCLUDED.broker_tunnel_required,
            max_concurrent_runs = EXCLUDED.max_concurrent_runs,
            enabled = EXCLUDED.enabled,
            updated_at = now()
        RETURNING {_HOST_COLUMNS}
        """,
        resolved_id,
        clean_name,
        host_kind,
        str(ssh_host or "").strip(),
        str(remote_workdir or "").strip(),
        str(container_image or "").strip(),
        json.dumps(recipe_dict, ensure_ascii=False),
        bool(broker_tunnel_required),
        runs,
        bool(enabled),
    )
    return _normalize_host_row(row)


async def update_host_doctor_result(
    host_id: str,
    *,
    status: str,
    report_json: Mapping[str, Any],
    pool=None,
) -> dict[str, Any] | None:
    if status not in VALID_DOCTOR_STATUSES:
        raise ValueError(f"unsupported doctor status: {status!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE execution_hosts
        SET last_doctor_status = $2,
            last_doctor_at = now(),
            last_doctor_json = $3::jsonb,
            updated_at = now()
        WHERE host_id = $1
        RETURNING {_HOST_COLUMNS}
        """,
        host_id,
        status,
        json.dumps(dict(report_json), ensure_ascii=False),
    )
    return _normalize_host_row(row) if row is not None else None


async def count_active_instances_for_host(host_id: str, *, pool=None) -> int:
    pool = pool or get_pool()
    count = await pool.fetchval(
        """
        SELECT COUNT(*)
        FROM workspace_env_instance_leases l
        JOIN workspace_env_instances i ON i.instance_id = l.instance_id
        WHERE l.host_id = $1
          AND i.state <> 'destroyed'
        """,
        host_id,
    )
    return int(count or 0)


async def delete_host(host_id_or_name: str, *, pool=None) -> bool:
    pool = pool or get_pool()
    host = await get_host(host_id_or_name, pool=pool)
    if host is None:
        return False
    active = await count_active_instances_for_host(host["host_id"], pool=pool)
    if active > 0:
        raise ValueError(
            f"cannot delete execution host {host['name']!r}: {active} active unreaped instance(s) remain"
        )
    active_runs = await list_active_host_runs(host["host_id"], pool=pool)
    if active_runs:
        raise ValueError(
            f"cannot delete execution host {host['name']!r}: {len(active_runs)} active run slot(s) remain"
        )
    tag = await pool.execute(
        "DELETE FROM execution_hosts WHERE host_id = $1",
        host["host_id"],
    )
    if tag == "DELETE 1":
        await pool.execute(
            "DELETE FROM system_settings WHERE key = $1",
            _active_runs_setting_key(host["host_id"]),
        )
    return tag == "DELETE 1"


# --- Atomic Execution Host Concurrency Slots ---

_ACTIVE_RUNS_KEY_PREFIX = "execution_host.active_runs."


def _active_runs_setting_key(host_id: str) -> str:
    return f"{_ACTIVE_RUNS_KEY_PREFIX}{host_id}"


def _parse_active_runs_map(raw: str | None, *, now: datetime) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    live: dict[str, str] = {}
    for run_id, exp_raw in parsed.items():
        rid = str(run_id or "").strip()
        if not rid or not isinstance(exp_raw, str):
            continue
        try:
            exp_dt = datetime.fromisoformat(exp_raw)
        except ValueError:
            continue
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if exp_dt > now:
            live[rid] = exp_dt.astimezone(timezone.utc).isoformat()
    return live


async def _count_extra_leased_runs(
    conn,
    host_id: str,
    *,
    known_run_ids: set[str],
    now: datetime,
) -> int:
    rows = await conn.fetch(
        """
        SELECT l.instance_id, l.owner_run_id
        FROM workspace_env_instance_leases l
        JOIN workspace_env_instances i ON i.instance_id = l.instance_id
        WHERE l.host_id = $1
          AND i.state <> 'destroyed'
          AND (l.lease_expires_at IS NULL OR l.lease_expires_at > $2)
        """,
        host_id,
        now,
    )
    extra = 0
    for row in rows:
        owner_rid = str(row["owner_run_id"] or "").strip()
        if owner_rid and owner_rid in known_run_ids:
            continue
        extra += 1
    return extra


async def _write_active_runs_map(conn, host_id: str, active_map: Mapping[str, str]) -> None:
    key = _active_runs_setting_key(host_id)
    if not active_map:
        await conn.execute("DELETE FROM system_settings WHERE key = $1", key)
        return
    await conn.execute(
        """
        INSERT INTO system_settings (key, value, updated_at)
        VALUES ($1, $2, now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        key,
        json.dumps(dict(active_map), ensure_ascii=False, sort_keys=True),
    )


async def acquire_host_run_slot(
    host_id: str,
    run_id: str,
    *,
    ttl_seconds: int = DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    pool=None,
) -> dict[str, Any]:
    """Atomically claim one run slot on ``execution_hosts.host_id`` respecting ``max_concurrent_runs``.

    Locks the ``execution_hosts`` row ``FOR UPDATE`` inside a transaction so concurrent
    callers contending for the last slot are serialized and at most one succeeds.
    Re-acquiring with the same ``run_id`` renews the existing slot idempotently.
    """
    clean_host = str(host_id or "").strip()
    clean_run = str(run_id or "").strip()
    if not clean_host:
        raise ValueError("host_id must be non-empty")
    if not clean_run:
        raise ValueError("run_id must be non-empty")
    ttl = max(30, min(86400, int(ttl_seconds)))
    now = datetime.now(timezone.utc)
    expires_iso = (now + timedelta(seconds=ttl)).isoformat()
    pool = pool or get_pool()

    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            host_row = await conn.fetchrow(
                """
                SELECT host_id, name, max_concurrent_runs, enabled
                FROM execution_hosts
                WHERE host_id = $1
                FOR UPDATE
                """,
                clean_host,
            )
            if host_row is None:
                raise LookupError(f"execution host not found: {clean_host!r}")
            host_name = str(host_row["name"])
            if not bool(host_row["enabled"]):
                raise ValueError(f"execution host {host_name!r} is disabled")
            limit = int(host_row["max_concurrent_runs"] or DEFAULT_MAX_CONCURRENT_RUNS)

            raw = await conn.fetchval(
                "SELECT value FROM system_settings WHERE key = $1",
                _active_runs_setting_key(clean_host),
            )
            active_map = _parse_active_runs_map(raw, now=now)
            extra_leases = await _count_extra_leased_runs(
                conn, clean_host, known_run_ids=set(active_map.keys()), now=now
            )
            total_active = len(active_map) + extra_leases

            if clean_run in active_map:
                active_map[clean_run] = expires_iso
                await _write_active_runs_map(conn, clean_host, active_map)
                return {
                    "admitted": True,
                    "reused": True,
                    "host_id": clean_host,
                    "host_name": host_name,
                    "run_id": clean_run,
                    "active_runs": total_active,
                    "max_concurrent_runs": limit,
                    "expires_at": expires_iso,
                }

            if total_active >= limit:
                # Persist any pruned expired entries before rejecting.
                await _write_active_runs_map(conn, clean_host, active_map)
                return {
                    "admitted": False,
                    "reused": False,
                    "host_id": clean_host,
                    "host_name": host_name,
                    "run_id": clean_run,
                    "active_runs": total_active,
                    "max_concurrent_runs": limit,
                    "expires_at": None,
                }

            active_map[clean_run] = expires_iso
            await _write_active_runs_map(conn, clean_host, active_map)
            return {
                "admitted": True,
                "reused": False,
                "host_id": clean_host,
                "host_name": host_name,
                "run_id": clean_run,
                "active_runs": total_active + 1,
                "max_concurrent_runs": limit,
                "expires_at": expires_iso,
            }


async def release_host_run_slot(
    host_id: str,
    run_id: str,
    *,
    pool=None,
) -> bool:
    """Release a previously acquired execution run slot on ``host_id``."""
    clean_host = str(host_id or "").strip()
    clean_run = str(run_id or "").strip()
    if not clean_host or not clean_run:
        return False
    now = datetime.now(timezone.utc)
    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            await conn.fetchrow(
                "SELECT host_id FROM execution_hosts WHERE host_id = $1 FOR UPDATE",
                clean_host,
            )
            raw = await conn.fetchval(
                "SELECT value FROM system_settings WHERE key = $1",
                _active_runs_setting_key(clean_host),
            )
            active_map = _parse_active_runs_map(raw, now=now)
            removed = active_map.pop(clean_run, None) is not None
            await _write_active_runs_map(conn, clean_host, active_map)
            return removed


async def list_active_host_runs(host_id: str, *, pool=None) -> list[dict[str, Any]]:
    """Return currently unexpired run slots held on ``host_id``."""
    clean_host = str(host_id or "").strip()
    if not clean_host:
        return []
    now = datetime.now(timezone.utc)
    pool = pool or get_pool()
    raw = await pool.fetchval(
        "SELECT value FROM system_settings WHERE key = $1",
        _active_runs_setting_key(clean_host),
    )
    active_map = _parse_active_runs_map(raw, now=now)
    return [
        {"host_id": clean_host, "run_id": rid, "expires_at": exp}
        for rid, exp in sorted(active_map.items())
    ]


async def reconcile_host_run_slots(
    host_id: str | None = None,
    *,
    active_run_ids: Iterable[str] | None = None,
    pool=None,
) -> dict[str, int]:
    """Prune expired or non-live run slots across one or all execution hosts."""
    now = datetime.now(timezone.utc)
    keep_set = {str(rid).strip() for rid in active_run_ids if str(rid).strip()} if active_run_ids is not None else None
    pool = pool or get_pool()

    if host_id is not None:
        host_ids = [str(host_id).strip()]
    else:
        rows = await pool.fetch("SELECT host_id FROM execution_hosts ORDER BY host_id ASC")
        host_ids = [str(r["host_id"]) for r in rows]

    pruned_total = 0
    active_total = 0
    for hid in host_ids:
        if not hid:
            continue
        async with _connection(pool) as conn:
            own = hasattr(conn, "is_in_transaction") and not conn.is_in_transaction()
            async with conn.transaction() if own else nullcontext():
                host_row = await conn.fetchrow(
                    "SELECT host_id FROM execution_hosts WHERE host_id = $1 FOR UPDATE",
                    hid,
                )
                if host_row is None:
                    continue
                raw = await conn.fetchval(
                    "SELECT value FROM system_settings WHERE key = $1",
                    _active_runs_setting_key(hid),
                )
                if not raw:
                    continue
                try:
                    raw_parsed = json.loads(raw)
                    before_count = len(raw_parsed) if isinstance(raw_parsed, Mapping) else 0
                except (TypeError, ValueError):
                    before_count = 0
                live_map = _parse_active_runs_map(raw, now=now)
                if keep_set is not None:
                    live_map = {rid: exp for rid, exp in live_map.items() if rid in keep_set}
                pruned_total += max(0, before_count - len(live_map))
                active_total += len(live_map)
                await _write_active_runs_map(conn, hid, live_map)

    return {
        "hosts_checked": len(host_ids),
        "pruned": pruned_total,
        "active": active_total,
    }


# --- Instance Leases ---


async def upsert_instance_lease(
    instance_id: str,
    *,
    host_id: str | None = None,
    owner_run_id: str | None = None,
    broker_lease_id: str | None = None,
    ttl_seconds: int = DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    auto_reap_on_failure: bool = True,
    pool=None,
) -> dict[str, Any]:
    ttl = max(30, min(86400, int(ttl_seconds)))
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO workspace_env_instance_leases (
            instance_id, host_id, owner_run_id, broker_lease_id,
            heartbeat_at, lease_expires_at, auto_reap_on_failure, updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, now())
        ON CONFLICT (instance_id) DO UPDATE SET
            host_id = COALESCE(EXCLUDED.host_id, workspace_env_instance_leases.host_id),
            owner_run_id = COALESCE(EXCLUDED.owner_run_id, workspace_env_instance_leases.owner_run_id),
            broker_lease_id = COALESCE(EXCLUDED.broker_lease_id, workspace_env_instance_leases.broker_lease_id),
            heartbeat_at = EXCLUDED.heartbeat_at,
            lease_expires_at = EXCLUDED.lease_expires_at,
            auto_reap_on_failure = EXCLUDED.auto_reap_on_failure,
            updated_at = now()
        RETURNING {_LEASE_COLUMNS}
        """,
        instance_id,
        host_id,
        owner_run_id,
        broker_lease_id,
        now,
        expires_at,
        bool(auto_reap_on_failure),
    )
    return _normalize_lease_row(row)


async def get_instance_lease(instance_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_LEASE_COLUMNS} FROM workspace_env_instance_leases WHERE instance_id = $1",
        instance_id,
    )
    return _normalize_lease_row(row) if row is not None else None


async def renew_instance_lease(
    instance_id: str,
    *,
    ttl_seconds: int = DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    pool=None,
) -> dict[str, Any] | None:
    ttl = max(30, min(86400, int(ttl_seconds)))
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE workspace_env_instance_leases
        SET heartbeat_at = $2,
            lease_expires_at = $3,
            updated_at = now()
        WHERE instance_id = $1
        RETURNING {_LEASE_COLUMNS}
        """,
        instance_id,
        now,
        expires_at,
    )
    return _normalize_lease_row(row) if row is not None else None


async def record_reap_attempt(instance_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE workspace_env_instance_leases
        SET reap_attempts = reap_attempts + 1,
            last_reap_attempt_at = now(),
            updated_at = now()
        WHERE instance_id = $1
        RETURNING {_LEASE_COLUMNS}
        """,
        instance_id,
    )
    return _normalize_lease_row(row) if row is not None else None


async def list_orphan_candidates(
    *,
    host_id: str | None = None,
    stale_minutes: int | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    """Find non-destroyed instances whose lease expired, whose task ended/disappeared, or that are stale."""
    pool = pool or get_pool()
    capped = max(1, min(int(limit), 500))
    now = datetime.now(timezone.utc)
    stale_cutoff = (
        now - timedelta(minutes=max(1, int(stale_minutes)))
        if stale_minutes is not None
        else None
    )
    rows = await pool.fetch(
        """
        SELECT
            i.instance_id,
            i.project_id,
            i.task_id,
            i.provider_kind,
            i.state,
            i.endpoint_meta,
            i.last_error,
            i.created_at,
            i.updated_at,
            l.host_id,
            l.owner_run_id,
            l.broker_lease_id,
            l.lease_expires_at,
            l.reap_attempts,
            l.last_reap_attempt_at,
            t.status AS task_status
        FROM workspace_env_instances i
        LEFT JOIN workspace_env_instance_leases l ON l.instance_id = i.instance_id
        LEFT JOIN tasks t ON t.id = i.task_id
        WHERE i.state IN ('provisioning', 'ready', 'failed', 'destroying')
          AND ($1::text IS NULL OR l.host_id = $1)
          AND (
              (l.lease_expires_at IS NOT NULL AND l.lease_expires_at < $2)
              OR (i.task_id IS NOT NULL AND (t.id IS NULL OR t.status IN ('completed', 'failed', 'cancelled', 'stopped')))
              OR ($3::timestamptz IS NOT NULL AND i.updated_at < $3)
          )
        ORDER BY i.created_at ASC
        LIMIT $4
        """,
        host_id,
        now,
        stale_cutoff,
        capped,
    )
    results: list[dict[str, Any]] = []
    for row in rows:
        raw_meta = _decode_json(row.get("endpoint_meta"), fallback={})
        results.append({
            "instance_id": str(row["instance_id"]),
            "project_id": str(row["project_id"]),
            "task_id": str(row["task_id"]) if row.get("task_id") is not None else None,
            "provider_kind": str(row["provider_kind"]),
            "state": str(row["state"]),
            "endpoint_meta": dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
            "last_error": str(row.get("last_error") or ""),
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at")),
            "host_id": str(row["host_id"]) if row.get("host_id") is not None else None,
            "owner_run_id": str(row["owner_run_id"]) if row.get("owner_run_id") is not None else None,
            "broker_lease_id": str(row["broker_lease_id"]) if row.get("broker_lease_id") is not None else None,
            "lease_expires_at": _iso(row.get("lease_expires_at")),
            "reap_attempts": int(row.get("reap_attempts") or 0),
            "last_reap_attempt_at": _iso(row.get("last_reap_attempt_at")),
            "task_status": str(row["task_status"]) if row.get("task_status") is not None else None,
        })
    return results


# --- Reap Audit ---


async def record_reap_audit(
    *,
    instance_id: str,
    trigger_reason: str,
    outcome: str,
    host_id: str | None = None,
    duration_ms: int = 0,
    error_summary: str = "",
    pool=None,
) -> dict[str, Any]:
    if trigger_reason not in VALID_REAP_REASONS:
        raise ValueError(f"unsupported trigger_reason: {trigger_reason!r}")
    if outcome not in VALID_REAP_OUTCOMES:
        raise ValueError(f"unsupported outcome: {outcome!r}")
    pool = pool or get_pool()
    audit_id = _new_audit_id()
    row = await pool.fetchrow(
        f"""
        INSERT INTO workspace_env_reap_audit (
            audit_id, instance_id, host_id, trigger_reason, outcome, duration_ms, error_summary
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING {_AUDIT_COLUMNS}
        """,
        audit_id,
        str(instance_id).strip(),
        host_id,
        trigger_reason,
        outcome,
        max(0, int(duration_ms)),
        str(error_summary or "")[:MAX_ERROR_CHARS],
    )
    return _normalize_audit_row(row)


async def list_reap_audit(
    *,
    instance_id: str | None = None,
    host_id: str | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    capped = max(1, min(int(limit), 500))
    rows = await pool.fetch(
        f"""
        SELECT {_AUDIT_COLUMNS}
        FROM workspace_env_reap_audit
        WHERE ($1::text IS NULL OR instance_id = $1)
          AND ($2::text IS NULL OR host_id = $2)
        ORDER BY created_at DESC, audit_id DESC
        LIMIT $3
        """,
        instance_id,
        host_id,
        capped,
    )
    return [_normalize_audit_row(row) for row in rows]
