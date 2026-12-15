"""Event-Driven Webhook Gateway (Phase E2) schema additions.

Adds ``webhooks`` and ``webhook_deliveries`` tables for declarative inbound
webhook routing (``where_rules``, ``pick_paths``, ``subject_from`` subject
folding) and delivery audit/deduplication. Signing secrets stay exclusively
on local disk under ``<runtime_root>/.local/webhooks/``.
"""

from __future__ import annotations

import asyncpg

name = "webhooks_gateway"
order = pending_order = 2680

_WEBHOOKS_DDL = """\
CREATE TABLE IF NOT EXISTS webhooks (
    webhook_id        TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    enabled           BOOLEAN NOT NULL DEFAULT true,
    secret_hint       TEXT NOT NULL DEFAULT '',
    signature_header  TEXT NOT NULL DEFAULT 'X-Hub-Signature-256',
    where_rules       JSONB NOT NULL DEFAULT '[]'::jsonb,
    pick_paths        JSONB NOT NULL DEFAULT '[]'::jsonb,
    subject_from      JSONB NOT NULL DEFAULT '[]'::jsonb,
    target_kind       TEXT NOT NULL
                      CHECK (target_kind IN ('manager', 'task')),
    target_manager_id TEXT NOT NULL DEFAULT 'manager',
    target_project_id TEXT NULL,
    prompt_template   TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_WEBHOOK_DELIVERIES_DDL = """\
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id       TEXT PRIMARY KEY,
    webhook_id        TEXT NOT NULL
                      REFERENCES webhooks(webhook_id) ON DELETE CASCADE,
    external_event_id TEXT NOT NULL DEFAULT '',
    subject_key       TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL
                      CHECK (status IN ('accepted', 'folded', 'filtered', 'duplicate', 'failed')),
    target_ref        TEXT NOT NULL DEFAULT '',
    picked_payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    error             TEXT NOT NULL DEFAULT '',
    received_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_webhook_received
    ON webhook_deliveries (webhook_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_subject_received
    ON webhook_deliveries (webhook_id, subject_key, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_external_event
    ON webhook_deliveries (webhook_id, external_event_id);
"""

fresh_ddl = _WEBHOOKS_DDL + "\n" + _WEBHOOK_DELIVERIES_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS webhook_deliveries;
DROP TABLE IF EXISTS webhooks;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in ("webhooks", "webhook_deliveries"):
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return await _missing_tables(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_WEBHOOKS_DDL)
    await conn.execute(_WEBHOOK_DELIVERIES_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
