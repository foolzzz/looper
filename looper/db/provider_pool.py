"""Database storage helpers for Provider Multi-Account Login Pools (Phase E1).

Pure DB layer (never imports ``looper.agents``). Stores non-secret account
metadata, per-(account, quota_group) cooldowns and per-account quota windows;
actual OAuth tokens live only on local disk under
``<runtime_root>/.local/accounts/``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .connection import get_pool

VALID_RUNTIMES = frozenset({"agy", "claude-code", "codex", "grok"})
VALID_SLOTS = frozenset({"default", "legacy", "unified"})
VALID_STATUSES = frozenset({"active", "paused", "signed_out"})
VALID_QUOTA_GROUPS = frozenset({"all", "gemini", "3p"})

_WINDOW_FIELDS = (
    "quota_group",
    "status",
    "utilization",
    "resets_at",
    "window_minutes",
    "source",
    "record_id",
    "observed_at",
)


async def list_accounts(provider_id: str | None = None, *, pool=None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT account_id, provider_id, runtime_type, label, email_hint, subject_hash,
               auth_slot, status, priority, storage_relpath, last_used_at,
               last_quota_polled_at, last_error, created_at, updated_at
        FROM provider_pool_accounts
        WHERE ($1::text IS NULL OR provider_id = $1)
        ORDER BY provider_id ASC, priority ASC, last_used_at ASC NULLS FIRST, created_at ASC, account_id ASC
        """,
        provider_id,
    )
    return [dict(row) for row in rows]


async def get_account(account_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        SELECT account_id, provider_id, runtime_type, label, email_hint, subject_hash,
               auth_slot, status, priority, storage_relpath, last_used_at,
               last_quota_polled_at, last_error, created_at, updated_at
        FROM provider_pool_accounts
        WHERE account_id = $1
        """,
        account_id,
    )
    return dict(row) if row is not None else None


async def find_by_subject(provider_id: str, subject_hash: str, *, pool=None) -> dict[str, Any] | None:
    if not subject_hash:
        return None
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        SELECT account_id, provider_id, runtime_type, label, email_hint, subject_hash,
               auth_slot, status, priority, storage_relpath, last_used_at,
               last_quota_polled_at, last_error, created_at, updated_at
        FROM provider_pool_accounts
        WHERE provider_id = $1 AND subject_hash = $2
        ORDER BY created_at ASC
        LIMIT 1
        """,
        provider_id,
        subject_hash,
    )
    return dict(row) if row is not None else None


async def count_accounts(provider_id: str, *, pool=None) -> int:
    pool = pool or get_pool()
    value = await pool.fetchval(
        "SELECT count(*) FROM provider_pool_accounts WHERE provider_id = $1",
        provider_id,
    )
    return int(value or 0)


async def insert_account(
    *,
    account_id: str,
    provider_id: str,
    runtime_type: str,
    label: str,
    storage_relpath: str,
    email_hint: str = "",
    subject_hash: str = "",
    auth_slot: str = "default",
    status: str = "active",
    priority: int = 100,
    pool=None,
) -> dict[str, Any]:
    if runtime_type not in VALID_RUNTIMES:
        raise ValueError(f"unsupported runtime_type: {runtime_type!r}")
    if auth_slot not in VALID_SLOTS:
        raise ValueError(f"unsupported auth_slot: {auth_slot!r}")
    if status not in VALID_STATUSES:
        raise ValueError(f"unsupported status: {status!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO provider_pool_accounts (
            account_id, provider_id, runtime_type, label, email_hint, subject_hash,
            auth_slot, status, priority, storage_relpath
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        RETURNING account_id, provider_id, runtime_type, label, email_hint, subject_hash,
                  auth_slot, status, priority, storage_relpath, last_used_at,
                  last_quota_polled_at, last_error, created_at, updated_at
        """,
        account_id,
        provider_id,
        runtime_type,
        label,
        email_hint,
        subject_hash,
        auth_slot,
        status,
        int(priority),
        storage_relpath,
    )
    return dict(row)


async def update_account(
    account_id: str,
    *,
    label: str | None = None,
    priority: int | None = None,
    status: str | None = None,
    email_hint: str | None = None,
    subject_hash: str | None = None,
    auth_slot: str | None = None,
    last_error: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"unsupported status: {status!r}")
    if auth_slot is not None and auth_slot not in VALID_SLOTS:
        raise ValueError(f"unsupported auth_slot: {auth_slot!r}")
    sets: list[str] = ["updated_at = now()"]
    params: list[Any] = [account_id]

    def _add(column: str, value: Any) -> None:
        params.append(value)
        sets.append(f"{column} = ${len(params)}")

    if label is not None:
        _add("label", label)
    if priority is not None:
        _add("priority", int(priority))
    if status is not None:
        _add("status", status)
    if email_hint is not None:
        _add("email_hint", email_hint)
    if subject_hash is not None:
        _add("subject_hash", subject_hash)
    if auth_slot is not None:
        _add("auth_slot", auth_slot)
    if last_error is not None:
        _add("last_error", last_error[:500])

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE provider_pool_accounts
        SET {", ".join(sets)}
        WHERE account_id = $1
        RETURNING account_id, provider_id, runtime_type, label, email_hint, subject_hash,
                  auth_slot, status, priority, storage_relpath, last_used_at,
                  last_quota_polled_at, last_error, created_at, updated_at
        """,
        *params,
    )
    return dict(row) if row is not None else None


async def touch_account_used(
    account_id: str, *, used_at: datetime | None = None, pool=None
) -> None:
    pool = pool or get_pool()
    at = used_at or datetime.now(timezone.utc)
    await pool.execute(
        "UPDATE provider_pool_accounts SET last_used_at = $2, updated_at = now() WHERE account_id = $1",
        account_id,
        at,
    )


async def touch_quota_polled(
    account_id: str,
    *,
    polled_at: datetime | None = None,
    last_error: str | None = None,
    pool=None,
) -> None:
    pool = pool or get_pool()
    at = polled_at or datetime.now(timezone.utc)
    if last_error is None:
        await pool.execute(
            "UPDATE provider_pool_accounts SET last_quota_polled_at = $2, updated_at = now() WHERE account_id = $1",
            account_id,
            at,
        )
    else:
        await pool.execute(
            """
            UPDATE provider_pool_accounts
            SET last_quota_polled_at = $2, last_error = $3, updated_at = now()
            WHERE account_id = $1
            """,
            account_id,
            at,
            last_error[:500],
        )


async def mark_account_status(
    account_id: str, status: str, *, last_error: str = "", pool=None
) -> dict[str, Any] | None:
    return await update_account(account_id, status=status, last_error=last_error, pool=pool)


async def delete_account(account_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        DELETE FROM provider_pool_accounts
        WHERE account_id = $1
        RETURNING account_id, provider_id, runtime_type, label, storage_relpath
        """,
        account_id,
    )
    return dict(row) if row is not None else None


async def list_cooldowns(
    *, provider_id: str | None = None, account_id: str | None = None, pool=None
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT c.account_id, a.provider_id, c.quota_group, c.reason,
               c.cooldown_until, c.until_known, c.backoff_step, c.record_id, c.updated_at
        FROM provider_pool_cooldowns c
        JOIN provider_pool_accounts a ON a.account_id = c.account_id
        WHERE ($1::text IS NULL OR a.provider_id = $1)
          AND ($2::text IS NULL OR c.account_id = $2)
        ORDER BY c.account_id ASC, c.quota_group ASC
        """,
        provider_id,
        account_id,
    )
    return [dict(row) for row in rows]


async def get_cooldown(
    account_id: str, quota_group: str, *, pool=None
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        SELECT account_id, quota_group, reason, cooldown_until, until_known,
               backoff_step, record_id, updated_at
        FROM provider_pool_cooldowns
        WHERE account_id = $1 AND quota_group = $2
        """,
        account_id,
        quota_group,
    )
    return dict(row) if row is not None else None


async def upsert_cooldown(
    account_id: str,
    quota_group: str,
    *,
    reason: str,
    cooldown_until: datetime,
    until_known: bool,
    backoff_step: int,
    record_id: int | None = None,
    pool=None,
) -> dict[str, Any]:
    if quota_group not in VALID_QUOTA_GROUPS:
        raise ValueError(f"unsupported quota_group: {quota_group!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO provider_pool_cooldowns (
            account_id, quota_group, reason, cooldown_until, until_known,
            backoff_step, record_id, updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, now())
        ON CONFLICT (account_id, quota_group) DO UPDATE SET
            reason = EXCLUDED.reason,
            cooldown_until = GREATEST(provider_pool_cooldowns.cooldown_until, EXCLUDED.cooldown_until),
            until_known = EXCLUDED.until_known,
            backoff_step = EXCLUDED.backoff_step,
            record_id = COALESCE(EXCLUDED.record_id, provider_pool_cooldowns.record_id),
            updated_at = now()
        RETURNING account_id, quota_group, reason, cooldown_until, until_known,
                  backoff_step, record_id, updated_at
        """,
        account_id,
        quota_group,
        reason[:100],
        cooldown_until,
        bool(until_known),
        int(backoff_step),
        record_id,
    )
    return dict(row)


async def clear_cooldowns(
    account_id: str, quota_group: str | None = None, *, pool=None
) -> int:
    pool = pool or get_pool()
    if quota_group is not None:
        if quota_group not in VALID_QUOTA_GROUPS:
            raise ValueError(f"unsupported quota_group: {quota_group!r}")
        tag = await pool.execute(
            "DELETE FROM provider_pool_cooldowns WHERE account_id = $1 AND quota_group = $2",
            account_id,
            quota_group,
        )
    else:
        tag = await pool.execute(
            "DELETE FROM provider_pool_cooldowns WHERE account_id = $1",
            account_id,
        )
    parts = (tag or "").split()
    return int(parts[-1]) if parts and parts[-1].isdigit() else 0


async def upsert_window(
    account_id: str,
    provider_id: str,
    window_name: str,
    fields: Mapping[str, Any],
    *,
    pool=None,
) -> None:
    """Apply a newer per-account quota observation atomically."""
    if set(fields) - set(_WINDOW_FIELDS) or not {"status", "source", "observed_at"} <= fields.keys():
        raise ValueError(
            "a pool limit observation requires status, source and observed_at, with only window fields"
        )
    normalized = dict(fields)
    quota_group = normalized.setdefault("quota_group", "all")
    if quota_group not in VALID_QUOTA_GROUPS:
        raise ValueError(f"unsupported quota_group: {quota_group!r}")
    pool = pool or get_pool()
    values = [normalized.get(name) for name in _WINDOW_FIELDS]
    present = [name in normalized for name in _WINDOW_FIELDS]
    offset = 4 + len(_WINDOW_FIELDS)
    updates = ", ".join(
        f"{col}=CASE WHEN ${offset + idx} THEN EXCLUDED.{col} ELSE provider_pool_limit_windows.{col} END"
        for idx, col in enumerate(_WINDOW_FIELDS)
    )
    placeholders = ",".join(f"${i}" for i in range(4, 4 + len(_WINDOW_FIELDS)))
    await pool.execute(
        f"INSERT INTO provider_pool_limit_windows(account_id,provider_id,window_name,{','.join(_WINDOW_FIELDS)}) "
        f"VALUES($1,$2,$3,{placeholders}) "
        f"ON CONFLICT(account_id,window_name) DO UPDATE SET provider_id=EXCLUDED.provider_id, {updates} "
        "WHERE EXCLUDED.observed_at >= provider_pool_limit_windows.observed_at",
        account_id,
        provider_id,
        window_name,
        *values,
        *present,
    )


async def list_windows(
    *, provider_id: str | None = None, account_id: str | None = None, pool=None
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT account_id, provider_id, quota_group, window_name, status,
               utilization, resets_at, window_minutes, source, record_id, observed_at
        FROM provider_pool_limit_windows
        WHERE ($1::text IS NULL OR provider_id = $1)
          AND ($2::text IS NULL OR account_id = $2)
        ORDER BY provider_id ASC, account_id ASC, window_name ASC
        """,
        provider_id,
        account_id,
    )
    return [dict(row) for row in rows]
