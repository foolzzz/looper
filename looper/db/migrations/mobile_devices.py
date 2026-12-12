"""Mobile Backend Foundation (Phase M1) schema additions.

Adds ``mobile_devices``, ``mobile_pairing_codes`` and ``mobile_push_deliveries``
for platform-neutral mobile device pairing, single-device bearer tokens, and
direct APNs/FCM push delivery accounting.
"""

from __future__ import annotations

import asyncpg

name = "mobile_devices"
order = pending_order = 2650

_MOBILE_DEVICES_DDL = """\
CREATE TABLE IF NOT EXISTS mobile_devices (
    device_id                 TEXT PRIMARY KEY,
    name                      TEXT NOT NULL,
    platform                  TEXT NOT NULL CHECK (platform IN ('ios', 'android')),
    os_version                TEXT NOT NULL DEFAULT '',
    app_version               TEXT NOT NULL DEFAULT '',
    scope                     TEXT NOT NULL DEFAULT 'full'
                              CHECK (scope IN ('full', 'read_only')),
    token_hash                TEXT NOT NULL UNIQUE,
    token_prefix              TEXT NOT NULL,
    push_provider             TEXT NOT NULL DEFAULT 'none'
                              CHECK (push_provider IN ('apns', 'apns_sandbox', 'fcm', 'none')),
    push_token                TEXT NULL,
    live_activity_tokens      JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_seen_at              TIMESTAMPTZ NULL,
    last_ip_hint              TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at                TIMESTAMPTZ NULL
);
CREATE INDEX IF NOT EXISTS idx_mobile_devices_active
    ON mobile_devices (revoked_at, created_at DESC);
"""

_MOBILE_PAIRING_CODES_DDL = """\
CREATE TABLE IF NOT EXISTS mobile_pairing_codes (
    code_hash                 TEXT PRIMARY KEY,
    label                     TEXT NOT NULL DEFAULT '',
    scope                     TEXT NOT NULL DEFAULT 'full'
                              CHECK (scope IN ('full', 'read_only')),
    expires_at                TIMESTAMPTZ NOT NULL,
    used_at                   TIMESTAMPTZ NULL,
    used_device_id            TEXT NULL REFERENCES mobile_devices(device_id) ON DELETE SET NULL,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_mobile_pairing_expires
    ON mobile_pairing_codes (expires_at);
"""

_MOBILE_PUSH_DELIVERIES_DDL = """\
CREATE TABLE IF NOT EXISTS mobile_push_deliveries (
    id                        BIGSERIAL PRIMARY KEY,
    device_id                 TEXT NOT NULL REFERENCES mobile_devices(device_id) ON DELETE CASCADE,
    event_kind                TEXT NOT NULL CHECK (
                                  event_kind IN ('gate_opened', 'client_confirm', 'cost_hold',
                                                 'task_completed', 'oncall_alert', 'test')
                              ),
    entity_id                 TEXT NOT NULL DEFAULT '',
    status                    TEXT NOT NULL CHECK (status IN ('sent', 'failed', 'skipped')),
    error_code                TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_mobile_push_dedup
    ON mobile_push_deliveries (device_id, event_kind, entity_id, created_at DESC);
"""

fresh_ddl = (
    _MOBILE_DEVICES_DDL
    + "\n"
    + _MOBILE_PAIRING_CODES_DDL
    + "\n"
    + _MOBILE_PUSH_DELIVERIES_DDL
)

rollback_ddl = """\
DROP TABLE IF EXISTS mobile_push_deliveries;
DROP TABLE IF EXISTS mobile_pairing_codes;
DROP TABLE IF EXISTS mobile_devices;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in ("mobile_devices", "mobile_pairing_codes", "mobile_push_deliveries"):
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return await _missing_tables(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_MOBILE_DEVICES_DDL)
    await conn.execute(_MOBILE_PAIRING_CODES_DDL)
    await conn.execute(_MOBILE_PUSH_DELIVERIES_DDL)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
