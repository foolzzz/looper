"""Add unified work_items, work_item_events, and work_item_links tables (Migration 2840)."""

from __future__ import annotations

import asyncpg

name = "work_items_and_needs_you"
order = pending_order = 2840

_TABLES = ("work_items", "work_item_events", "work_item_links")

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS work_items (
    item_id            TEXT PRIMARY KEY,
    title              TEXT NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 200),
    summary            TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'planned'
                       CHECK (status IN (
                           'planned', 'in_progress', 'waiting',
                           'needs_you', 'done', 'cancelled'
                       )),
    priority           TEXT NOT NULL DEFAULT 'normal'
                       CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    manager_id         TEXT NOT NULL DEFAULT 'manager'
                       REFERENCES managers(id) ON DELETE RESTRICT,
    project_id         TEXT NULL REFERENCES projects(id) ON DELETE SET NULL,
    session_key        TEXT NULL,
    worker_dispatch_id TEXT NULL,

    source_kind        TEXT NULL CHECK (source_kind IS NULL OR source_kind IN (
                           'user_gate', 'ledger', 'attention', 'automation',
                           'watch_pr', 'contract_gate', 'manual'
                       )),
    source_ref         TEXT NULL,

    asks_json          JSONB NOT NULL DEFAULT '[]'::jsonb
                       CHECK (jsonb_typeof(asks_json) = 'array'),
    answers_json       JSONB NOT NULL DEFAULT '[]'::jsonb
                       CHECK (jsonb_typeof(answers_json) = 'array'),
    needs_you_since    TIMESTAMPTZ NULL,

    wake_source_kind   TEXT NULL CHECK (wake_source_kind IS NULL OR wake_source_kind IN (
                           'automation', 'watch', 'webhook', 'timer'
                       )),
    wake_source_id     TEXT NULL,
    wake_at            TIMESTAMPTZ NULL,
    wake_reason        TEXT NOT NULL DEFAULT '',
    wake_fired_at      TIMESTAMPTZ NULL,

    version            INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_by         TEXT NOT NULL DEFAULT 'system',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at          TIMESTAMPTZ NULL,

    CONSTRAINT work_items_source_pair_check
        CHECK ((source_kind IS NULL) = (source_ref IS NULL)),
    CONSTRAINT work_items_waiting_wake_check
        CHECK (
            status <> 'waiting'
            OR (wake_at IS NOT NULL AND (wake_source_kind IS NOT NULL OR wake_source_id IS NULL))
        ),
    CONSTRAINT work_items_needs_you_asks_check
        CHECK (status <> 'needs_you' OR jsonb_array_length(asks_json) >= 1)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_work_items_active_source
    ON work_items (source_kind, source_ref)
    WHERE source_kind IS NOT NULL AND status NOT IN ('done', 'cancelled');

CREATE INDEX IF NOT EXISTS idx_work_items_status_updated
    ON work_items (status, priority, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_work_items_manager_status
    ON work_items (manager_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_work_items_waiting_wake_at
    ON work_items (wake_at ASC)
    WHERE status = 'waiting' AND wake_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS work_item_events (
    event_id           BIGSERIAL PRIMARY KEY,
    item_id            TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    event_type         TEXT NOT NULL CHECK (event_type IN (
                           'created', 'updated', 'status_changed', 'commented',
                           'linked', 'unlinked', 'asked', 'answered',
                           'wake_scheduled', 'wake_fired', 'synced_from_source'
                       )),
    actor_kind         TEXT NOT NULL CHECK (actor_kind IN ('user', 'agent', 'system', 'channel')),
    actor_id           TEXT NOT NULL DEFAULT '',
    via                TEXT NOT NULL DEFAULT 'api'
                       CHECK (via IN ('dashboard', 'lark', 'telegram', 'cli', 'api', 'desktop', 'ios', 'system')),
    from_status        TEXT NULL,
    to_status          TEXT NULL,
    payload_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(payload_json) = 'object'),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_work_item_events_item_time
    ON work_item_events (item_id, event_id DESC);

CREATE TABLE IF NOT EXISTS work_item_links (
    link_id            BIGSERIAL PRIMARY KEY,
    item_id            TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    target_kind        TEXT NOT NULL CHECK (target_kind IN (
                           'task', 'session', 'worker_dispatch', 'user_gate',
                           'ledger', 'pr', 'automation', 'watch', 'change_package', 'url'
                       )),
    target_ref         TEXT NOT NULL CHECK (char_length(btrim(target_ref)) BETWEEN 1 AND 512),
    relation           TEXT NOT NULL DEFAULT 'related'
                       CHECK (relation IN ('owns', 'blocks', 'blocked_by', 'woken_by', 'produced', 'related')),
    metadata_json      JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(metadata_json) = 'object'),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (item_id, target_kind, target_ref, relation)
);

CREATE INDEX IF NOT EXISTS idx_work_item_links_target
    ON work_item_links (target_kind, target_ref);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS work_item_links;
DROP TABLE IF EXISTS work_item_events;
DROP TABLE IF EXISTS work_items;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
