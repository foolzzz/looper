"""PostgreSQL store for paired mobile devices, one-time pairing codes and push deliveries.

Only SHA-256 digests of pairing codes and device bearer tokens are stored.
Device tokens have the fixed prefix ``looper_dev_`` with 256 bits of random entropy
and are returned in plaintext exactly once during pairing exchange.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from typing import Any

import asyncpg

from .connection import get_pool

TOKEN_PREFIX = "looper_dev_"
VALID_PLATFORMS = frozenset({"ios", "android", "macos", "windows", "linux"})
VALID_SCOPES = frozenset({"full", "read_only"})
VALID_PUSH_PROVIDERS = frozenset({"apns", "apns_sandbox", "fcm", "none"})
VALID_PUSH_EVENTS = frozenset({
    "gate_opened",
    "client_confirm",
    "cost_hold",
    "task_completed",
    "oncall_alert",
    "test",
})
VALID_DELIVERY_STATUSES = frozenset({"sent", "failed", "skipped"})

DEFAULT_PAIRING_TTL_SECONDS = 60
MIN_PAIRING_TTL_SECONDS = 15
MAX_PAIRING_TTL_SECONDS = 300
TOUCH_SECONDS = 60
MAX_NAME_CHARS = 80
MAX_LABEL_CHARS = 80
MAX_VERSION_CHARS = 64
MAX_IP_HINT_CHARS = 64
MAX_PUSH_TOKEN_CHARS = 512
MAX_LIVE_ACTIVITY_ENTRIES = 64

_DEVICE_COLUMNS = (
    "device_id, name, platform, os_version, app_version, scope, token_prefix, "
    "push_provider, push_token, live_activity_tokens, last_seen_at, last_ip_hint, "
    "created_at, revoked_at"
)


class MobileDeviceError(ValueError):
    """Invalid input for a mobile device or pairing operation."""


def hash_secret(value: str) -> str:
    """SHA-256 hex digest of a pairing code or device token."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_text(value: Any, *, field: str, max_len: int, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = " ".join(value.strip().split())
    else:
        raise MobileDeviceError(f"{field} must be a string")
    if required and not text:
        raise MobileDeviceError(f"{field} is required")
    if len(text) > max_len:
        raise MobileDeviceError(f"{field} must be at most {max_len} characters")
    return text


def _normalize_scope(scope: Any) -> str:
    if not isinstance(scope, str) or scope not in VALID_SCOPES:
        raise MobileDeviceError("scope must be 'full' or 'read_only'")
    return scope


def _normalize_platform(platform: Any) -> str:
    if not isinstance(platform, str) or platform not in VALID_PLATFORMS:
        raise MobileDeviceError("platform must be one of 'ios', 'android', 'macos', 'windows', 'linux'")
    return platform


def _normalize_push_provider(provider: Any) -> str:
    if not isinstance(provider, str) or provider not in VALID_PUSH_PROVIDERS:
        raise MobileDeviceError("push_provider must be one of 'apns', 'apns_sandbox', 'fcm', 'none'")
    return provider


def _normalize_push_token(token: Any) -> str | None:
    if token is None:
        return None
    if not isinstance(token, str):
        raise MobileDeviceError("push_token must be a string or null")
    cleaned = token.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PUSH_TOKEN_CHARS or any(ord(ch) < 32 for ch in cleaned):
        raise MobileDeviceError("push_token is invalid")
    return cleaned


def _normalize_live_activity_tokens(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise MobileDeviceError("live_activity_tokens must be an object mapping task_id to token")
    if len(raw) > MAX_LIVE_ACTIVITY_ENTRIES:
        raise MobileDeviceError(f"live_activity_tokens cannot have more than {MAX_LIVE_ACTIVITY_ENTRIES} entries")
    cleaned: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 128:
            raise MobileDeviceError("live_activity_tokens keys must be non-empty task IDs")
        if val is None or val == "":
            continue
        token = _normalize_push_token(val)
        if token is not None:
            cleaned[key.strip()] = token
    return cleaned


def _parse_jsonb(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _device_view(row: Mapping[str, Any], *, include_push_token: bool = False) -> dict[str, Any]:
    live_tokens = _parse_jsonb(row.get("live_activity_tokens"))
    view: dict[str, Any] = {
        "device_id": row["device_id"],
        "name": row["name"],
        "platform": row["platform"],
        "os_version": row["os_version"],
        "app_version": row["app_version"],
        "scope": row["scope"],
        "token_prefix": row["token_prefix"],
        "push_provider": row["push_provider"],
        "has_push_token": bool(row.get("push_token")),
        "live_activity_count": len(live_tokens),
        "last_seen_at": row["last_seen_at"],
        "last_ip_hint": row["last_ip_hint"],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
        "active": row["revoked_at"] is None,
    }
    if include_push_token:
        view["push_token"] = row.get("push_token")
        view["live_activity_tokens"] = live_tokens
    return view


async def create_pairing_code(
    *,
    scope: str = "full",
    label: str = "",
    ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Create a one-time pairing code. Stores SHA-256 only; returns plaintext code once."""
    scope = _normalize_scope(scope)
    label = _normalize_text(label, field="label", max_len=MAX_LABEL_CHARS)
    if type(ttl_seconds) is not int or not (MIN_PAIRING_TTL_SECONDS <= ttl_seconds <= MAX_PAIRING_TTL_SECONDS):
        raise MobileDeviceError(
            f"ttl_seconds must be an integer between {MIN_PAIRING_TTL_SECONDS} and {MAX_PAIRING_TTL_SECONDS}"
        )
    pool = pool or get_pool()
    code = secrets.token_urlsafe(24)
    digest = hash_secret(code)
    row = await pool.fetchrow(
        "INSERT INTO mobile_pairing_codes (code_hash, label, scope, expires_at) "
        "VALUES ($1, $2, $3, now() + make_interval(secs => $4)) "
        "RETURNING label, scope, expires_at, created_at",
        digest,
        label,
        scope,
        float(ttl_seconds),
    )
    return {
        "code": code,
        "label": row["label"],
        "scope": row["scope"],
        "expires_at": row["expires_at"],
        "ttl_seconds": ttl_seconds,
    }


async def exchange_pairing_code(
    code: str,
    *,
    name: str,
    platform: str = "ios",
    os_version: str = "",
    app_version: str = "",
    push_provider: str = "none",
    push_token: str | None = None,
    ip_hint: str = "",
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], str] | None:
    """Atomically redeem a one-time pairing code and mint a single-device token.

    Returns ``(device_view, plaintext_token)`` on success, or ``None`` if the code
    is unknown, expired, or already redeemed.
    """
    if not isinstance(code, str) or not code.strip() or len(code) > 256:
        return None
    name = _normalize_text(name, field="name", max_len=MAX_NAME_CHARS, required=True)
    platform = _normalize_platform(platform)
    os_version = _normalize_text(os_version, field="os_version", max_len=MAX_VERSION_CHARS)
    app_version = _normalize_text(app_version, field="app_version", max_len=MAX_VERSION_CHARS)
    push_provider = _normalize_push_provider(push_provider)
    normalized_push_token = _normalize_push_token(push_token)
    if push_provider == "none":
        normalized_push_token = None
    ip_hint = _normalize_text(ip_hint, field="ip_hint", max_len=MAX_IP_HINT_CHARS)

    code_digest = hash_secret(code.strip())
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        claimed = await conn.fetchrow(
            "UPDATE mobile_pairing_codes "
            "SET used_at = now() "
            "WHERE code_hash = $1 AND used_at IS NULL AND expires_at > now() "
            "RETURNING code_hash, label, scope",
            code_digest,
        )
        if claimed is None or not hmac.compare_digest(claimed["code_hash"], code_digest):
            return None

        device_id = "dev-" + secrets.token_hex(6)
        plaintext_token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        token_digest = hash_secret(plaintext_token)
        token_prefix = plaintext_token[:14]

        device_row = await conn.fetchrow(
            f"INSERT INTO mobile_devices ("
            "  device_id, name, platform, os_version, app_version, scope, "
            "  token_hash, token_prefix, push_provider, push_token, last_seen_at, last_ip_hint"
            ") VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, now(), $11) "
            f"RETURNING {_DEVICE_COLUMNS}",
            device_id,
            name,
            platform,
            os_version,
            app_version,
            claimed["scope"],
            token_digest,
            token_prefix,
            push_provider,
            normalized_push_token,
            ip_hint,
        )
        await conn.execute(
            "UPDATE mobile_pairing_codes SET used_device_id = $1 WHERE code_hash = $2",
            device_id,
            code_digest,
        )
    return _device_view(device_row), plaintext_token


async def lookup_device_token(
    token: str,
    *,
    ip_hint: str = "",
    touch: bool = True,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Authenticate a ``looper_dev_`` bearer token.

    Returns ``(device_view, None)`` when valid, or ``(None, reason)`` where
    ``reason`` is ``"revoked"`` or ``"invalid"``.
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) < len(TOKEN_PREFIX) + 16:
        return None, "invalid"
    digest = hash_secret(token)
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT token_hash, {_DEVICE_COLUMNS} FROM mobile_devices WHERE token_hash = $1",
        digest,
    )
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return None, "invalid"
    if row["revoked_at"] is not None:
        return None, "revoked"
    if touch:
        clean_ip = _normalize_text(ip_hint, field="ip_hint", max_len=MAX_IP_HINT_CHARS) if ip_hint else ""
        try:
            await pool.execute(
                "UPDATE mobile_devices "
                "SET last_seen_at = now(), "
                "    last_ip_hint = CASE WHEN $3 <> '' THEN $3 ELSE last_ip_hint END "
                "WHERE device_id = $1 AND revoked_at IS NULL "
                "  AND (last_seen_at IS NULL OR last_seen_at < now() - make_interval(secs => $2))",
                row["device_id"],
                float(TOUCH_SECONDS),
                clean_ip,
            )
        except Exception:
            pass
    return _device_view(row), None


async def authenticate_device_token(
    token: str,
    *,
    ip_hint: str = "",
    touch: bool = True,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Authenticate a ``looper_dev_`` bearer token, returning the active device view or None."""
    device, _ = await lookup_device_token(token, ip_hint=ip_hint, touch=touch, pool=pool)
    return device


async def list_devices(*, include_revoked: bool = True, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """List paired devices (active first, newest first). Never returns token hashes or raw push tokens."""
    pool = pool or get_pool()
    where = "" if include_revoked else "WHERE revoked_at IS NULL "
    rows = await pool.fetch(
        f"SELECT {_DEVICE_COLUMNS} FROM mobile_devices {where}"
        "ORDER BY (revoked_at IS NOT NULL) ASC, created_at DESC, device_id DESC"
    )
    return [_device_view(row) for row in rows]


async def get_device(
    device_id: str,
    *,
    include_push_token: bool = False,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Fetch one device by id."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_DEVICE_COLUMNS} FROM mobile_devices WHERE device_id = $1",
        device_id,
    )
    return _device_view(row, include_push_token=include_push_token) if row else None


async def update_device(
    device_id: str,
    *,
    name: str | None = None,
    scope: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Update a non-revoked device's name and/or scope."""
    updates: list[str] = []
    params: list[Any] = [device_id]
    if name is not None:
        params.append(_normalize_text(name, field="name", max_len=MAX_NAME_CHARS, required=True))
        updates.append(f"name = ${len(params)}")
    if scope is not None:
        params.append(_normalize_scope(scope))
        updates.append(f"scope = ${len(params)}")
    if not updates:
        row = await (pool or get_pool()).fetchrow(
            f"SELECT {_DEVICE_COLUMNS} FROM mobile_devices WHERE device_id = $1 AND revoked_at IS NULL",
            device_id,
        )
        return _device_view(row) if row else None
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"UPDATE mobile_devices SET {', '.join(updates)} "
        f"WHERE device_id = $1 AND revoked_at IS NULL RETURNING {_DEVICE_COLUMNS}",
        *params,
    )
    return _device_view(row) if row else None


async def revoke_device(device_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Revoke an active device immediately; returns whether it was active."""
    pool = pool or get_pool()
    status = await pool.execute(
        "UPDATE mobile_devices SET revoked_at = now() WHERE device_id = $1 AND revoked_at IS NULL",
        device_id,
    )
    return status.endswith(" 1")


async def update_push_token(
    device_id: str,
    *,
    push_provider: str,
    push_token: str | None = None,
    live_activity_tokens: Mapping[str, Any] | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Update push provider, device push token, and optional live activity tokens on an active device."""
    provider = _normalize_push_provider(push_provider)
    token = None if provider == "none" else _normalize_push_token(push_token)
    pool = pool or get_pool()
    if live_activity_tokens is not None:
        normalized_live = _normalize_live_activity_tokens(live_activity_tokens)
        row = await pool.fetchrow(
            "UPDATE mobile_devices "
            "SET push_provider = $2, push_token = $3, live_activity_tokens = $4::jsonb "
            f"WHERE device_id = $1 AND revoked_at IS NULL RETURNING {_DEVICE_COLUMNS}",
            device_id,
            provider,
            token,
            json.dumps(normalized_live, ensure_ascii=False),
        )
    else:
        row = await pool.fetchrow(
            "UPDATE mobile_devices "
            "SET push_provider = $2, push_token = $3 "
            f"WHERE device_id = $1 AND revoked_at IS NULL RETURNING {_DEVICE_COLUMNS}",
            device_id,
            provider,
            token,
        )
    return _device_view(row) if row else None


async def clear_push_token(device_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Clear an invalid/unregistered push token on a device."""
    pool = pool or get_pool()
    status = await pool.execute(
        "UPDATE mobile_devices SET push_token = NULL WHERE device_id = $1 AND push_token IS NOT NULL",
        device_id,
    )
    return status.endswith(" 1")


async def list_push_targets(
    *,
    device_id: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Active devices that have an APNs push token registered."""
    pool = pool or get_pool()
    if device_id is not None:
        rows = await pool.fetch(
            f"SELECT {_DEVICE_COLUMNS} FROM mobile_devices "
            "WHERE device_id = $1 AND revoked_at IS NULL "
            "  AND push_provider IN ('apns', 'apns_sandbox') "
            "  AND push_token IS NOT NULL AND push_token <> ''",
            device_id,
        )
    else:
        rows = await pool.fetch(
            f"SELECT {_DEVICE_COLUMNS} FROM mobile_devices "
            "WHERE revoked_at IS NULL "
            "  AND push_provider IN ('apns', 'apns_sandbox') "
            "  AND push_token IS NOT NULL AND push_token <> '' "
            "ORDER BY created_at DESC"
        )
    return [_device_view(row, include_push_token=True) for row in rows]


async def record_push_delivery(
    device_id: str,
    event_kind: str,
    entity_id: str,
    status: str,
    error_code: str = "",
    *,
    pool: asyncpg.Pool | None = None,
) -> int:
    """Record one push delivery outcome for observability and deduplication."""
    if event_kind not in VALID_PUSH_EVENTS:
        raise MobileDeviceError(f"unsupported event_kind: {event_kind}")
    if status not in VALID_DELIVERY_STATUSES:
        raise MobileDeviceError(f"unsupported status: {status}")
    pool = pool or get_pool()
    row_id = await pool.fetchval(
        "INSERT INTO mobile_push_deliveries (device_id, event_kind, entity_id, status, error_code) "
        "VALUES ($1, $2, $3, $4, $5) RETURNING id",
        device_id,
        event_kind,
        str(entity_id or "")[:128],
        status,
        str(error_code or "")[:128],
    )
    return int(row_id)


async def recent_push_stats(hours: int = 24, *, pool: asyncpg.Pool | None = None) -> dict[str, int]:
    """Counts of sent, failed, and skipped deliveries over the last ``hours`` hours."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT status, count(*)::bigint AS cnt "
        "FROM mobile_push_deliveries "
        "WHERE created_at >= now() - make_interval(hours => $1) "
        "GROUP BY status",
        max(1, int(hours)),
    )
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    for row in rows:
        key = row["status"]
        if key in counts:
            counts[key] = int(row["cnt"])
    return counts


async def was_push_sent_recently(
    device_id: str,
    event_kind: str,
    entity_id: str,
    cooldown_seconds: int = 300,
    *,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Whether a push for ``(device_id, event_kind, entity_id)`` was already sent within ``cooldown_seconds``."""
    if cooldown_seconds <= 0:
        return False
    pool = pool or get_pool()
    return bool(
        await pool.fetchval(
            "SELECT EXISTS ("
            "  SELECT 1 FROM mobile_push_deliveries "
            "  WHERE device_id = $1 AND event_kind = $2 AND entity_id = $3 "
            "    AND status = 'sent' "
            "    AND created_at >= now() - make_interval(secs => $4)"
            ")",
            device_id,
            event_kind,
            str(entity_id or "")[:128],
            float(cooldown_seconds),
        )
    )
